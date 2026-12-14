"""Shared setup for the Threads, LinkedIn and X publication tests (NRC-34, NRC-36, NRC-71).

The publishing scene of tests/batch_world.py (NRC-12's real guard) plus one connected account
on each network in the brand's set, and the worker's step senders built on the HTTP fakes of
each network (tests/fake_threads.py, tests/linkedin_fake.py, tests/fake_x.py). Nothing calls
a real network. Tokens are fake values sealed with the test key.
"""

import hashlib
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import ChannelAccount
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_capabilities import linkedin as linkedin_record
from app.services.channel_capabilities import threads as threads_record
from app.services.channel_capabilities import x as x_record
from app.services.linkedin_accounts import LinkedInConfig, StoredTokens
from app.services.publication_approval import build_approval_guard
from app.services.threads_accounts import ThreadsConfig
from app.services.threads_api import HttpThreadsApi
from app.services.x_accounts import XConfig
from app.services.x_api import HttpXApi
from app.workers.publication_steps import LinkedInSender, StepSender, ThreadsSender, XSender
from app.workers.publications import Publishing
from tests import fake_threads, fake_x
from tests.approval_flow import API, add_image, create_creative, image_pin, image_run, validate
from tests.batch_world import IMAGE_BUCKET
from tests.conftest import owner_session
from tests.fake_threads import FakeThreads
from tests.fake_x import FakeX
from tests.linkedin_fake import ACCESS_1, ORG_ADMIN, FakeLinkedIn
from tests.publication_world import CIPHER, FakeMedia, Scene, due_now
from tests.social_world import Api

WEB = "https://app.example.org"
# 2,048 bytes, the size add_image records, so X's byte check matches the stored asset.
IMAGE_BYTES = b"\xff\xd8synthetic-image" + b"\x00" * (2048 - 17)


@dataclass
class StoredMedia(FakeMedia):
    """FakeMedia that also serves the approved image's bytes (X and LinkedIn upload them)."""

    content: bytes = IMAGE_BYTES
    reads: list[str] = field(default_factory=list)

    async def read(self, key: str, *, version_id: str | None = None) -> bytes:
        self.reads.append(key)
        return self.content


@dataclass
class Networks:
    x: FakeX
    threads: FakeThreads
    linkedin: FakeLinkedIn
    http: Mapping[AccountChannel, httpx.AsyncClient]
    media: StoredMedia
    accounts: dict[AccountChannel, UUID] = field(default_factory=dict)

    def senders(self) -> dict[AccountChannel, StepSender]:
        cipher = CIPHER
        x_config = XConfig(
            client_id=fake_x.CLIENT_ID,
            redirect_uri=f"{WEB}/x",
            authorize_url="https://x.com/i/oauth2/authorize",
            web_app_url=WEB,
            ttl=timedelta(minutes=10),
            # X sends only from a listed test account in test_only (NRC-71, #97).
            mode="test_only",
            cipher=cipher,
            test_user_ids=frozenset({fake_x.USER_ID}),
        )
        threads_config = ThreadsConfig(
            app_id=fake_threads.APP_ID,
            redirect_uri=f"{WEB}/threads",
            authorize_url="https://threads.com/oauth/authorize",
            web_app_url=WEB,
            ttl=timedelta(minutes=10),
            mode="live",
            cipher=cipher,
        )
        linkedin_config = LinkedInConfig(
            client_id="77abcdefgh1234",
            redirect_uri=f"{WEB}/linkedin",
            web_app_url=WEB,
            api_version="202611",
            ttl=timedelta(minutes=10),
            mode="live",
            member_posting=False,
            cipher=cipher,
        )
        x_api = HttpXApi(
            self.http[AccountChannel.X],
            api_base_url=fake_x.BASE,
            client_id=fake_x.CLIENT_ID,
            client_secret=SecretStr(fake_x.CLIENT_SECRET),
        )
        threads_api = HttpThreadsApi(
            self.http[AccountChannel.THREADS],
            base_url=fake_threads.BASE,
            version="v1.0",
            app_id=fake_threads.APP_ID,
            app_secret=SecretStr(fake_threads.APP_SECRET),
        )
        linkedin_api = self.linkedin.api(self.http[AccountChannel.LINKEDIN])
        return {
            AccountChannel.X: XSender(x_config, x_api, self.media),
            AccountChannel.THREADS: ThreadsSender(threads_config, threads_api),
            AccountChannel.LINKEDIN: LinkedInSender(linkedin_config, linkedin_api, self.media),
        }

    def publishing(self, scene: Scene, **changes: object) -> Publishing:
        guard = build_approval_guard()
        assert guard is not None
        values: dict[str, object] = {
            "guard": guard,
            "media": self.media,
            "steps": self.senders(),
            **changes,
        }
        return scene.publishing(**values)


@asynccontextmanager
async def networks() -> AsyncIterator[Networks]:
    x, threads, linkedin = FakeX(), FakeThreads(processing_polls=0), FakeLinkedIn()
    async with (
        httpx.AsyncClient(transport=x.transport(), timeout=5) as x_http,
        httpx.AsyncClient(transport=threads.transport(), timeout=5) as threads_http,
        linkedin.client() as linkedin_http,
    ):
        yield Networks(
            x,
            threads,
            linkedin,
            {
                AccountChannel.X: x_http,
                AccountChannel.THREADS: threads_http,
                AccountChannel.LINKEDIN: linkedin_http,
            },
            StoredMedia(bucket=IMAGE_BUCKET),
        )


async def connect_accounts(scene: Scene, nets: Networks) -> dict[AccountChannel, UUID]:
    """One connected account per network in tenant A, in the brand's set, with tokens the fakes
    accept: a long-lived Threads token, a LinkedIn Page token, an X refresh token."""
    tenant = scene.tenant
    later = datetime.now(UTC) + timedelta(days=50)
    rows: list[tuple[AccountChannel, str, str, list[str], Callable[[UUID], str]]] = [
        (
            AccountChannel.THREADS,
            fake_threads.USER_ID,
            threads_record.RECORD.version,
            sorted(threads_record.RECORD.scopes),
            lambda _: fake_threads.LONG_TOKEN,
        ),
        (
            AccountChannel.LINKEDIN,
            f"urn:li:organization:{ORG_ADMIN}",
            linkedin_record.RECORD.version,
            [],
            lambda _: "",
        ),
        (
            AccountChannel.X,
            fake_x.USER_ID,
            x_record.RECORD.version,
            sorted(x_record.RECORD.scopes),
            lambda _: nets.x.issue_refresh_token(),
        ),
    ]
    for channel, provider_id, version, scopes, token in rows:
        account_id = uuid4()
        context = f"channel-account:{tenant}:{account_id}"
        if channel is AccountChannel.LINKEDIN:
            sealed = StoredTokens(SecretStr(ACCESS_1), later, None, None).seal(
                CIPHER, context=context
            )
        else:
            sealed = CIPHER.encrypt(token(account_id), context=context)
        async with owner_session(scene.connection, tenant) as db:
            db.add(
                ChannelAccount(
                    id=account_id,
                    tenant_id=tenant,
                    channel=channel,
                    provider_account_id=provider_id,
                    page_id=provider_id,
                    name=f"Synthetic Clinic {channel.value}",
                    state=AccountState.TEST_ONLY
                    if channel is AccountChannel.X
                    else AccountState.CONNECTED,
                    missing_permissions=[],
                    granted_scopes=scopes,
                    token_encrypted=sealed,
                    token_expires_at=later,
                    capability_version=version,
                    connected_by="admin-a",
                    connected_at=datetime(2026, 12, 1, tzinfo=UTC),
                )
            )
        added = await Api(scene.client, scene.auth, tenant).put_account(scene.set_id, account_id)
        assert added.status_code in (200, 201, 204), added.text
        nets.accounts[channel] = account_id
    return nets.accounts


async def approve(
    scene: Scene,
    accounts: list[UUID],
    *,
    post_format: str = "text",
    caption: str | None = None,
    mime_type: str = "image/png",
    channel: str = "facebook",
) -> dict[str, Any]:
    """A Facebook (or Instagram) draft, validated, approved by reviewer-a for accounts."""
    tenant = scene.world.a
    extra: dict[str, Any] = {} if caption is None else {"caption": caption}
    creative = await create_creative(
        scene.client, scene.auth, tenant, channel=channel, post_format=post_format, **extra
    )
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    asset_id: UUID | None = None
    if post_format != "text":
        async with owner_session(scene.connection, tenant.tenant_id) as db:
            asset_id, checksum = await add_image(
                db, tenant, creative["id"], 1, mime_type=mime_type, content=IMAGE_BYTES
            )
            db.add(
                image_run(tenant, creative["id"], 1, checksum, pin=await image_pin(db, asset_id))
            )
    view = await manifest(scene, creative["id"], accounts)
    assert view["approvable"], view["blockers"]
    reviewer = scene.auth("reviewer-a", tenant.tenant_id)
    decided = await scene.client.post(
        f"{API}/approvals",
        headers=reviewer | {"Idempotency-Key": uuid4().hex},
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "channel_account_ids": [str(account) for account in accounts],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
        },
    )
    assert decided.status_code == 201, decided.text
    return {
        "creative_id": creative["id"],
        "asset_id": None if asset_id is None else str(asset_id),
        "approval_id": decided.json()["approval_id"],
        "manifest_sha256": view["manifest_sha256"],
        "manifest": view["manifest"],
    }


async def manifest(scene: Scene, creative_id: str, accounts: list[UUID]) -> dict[str, Any]:
    view = await scene.client.get(
        f"{API}/creatives/{creative_id}/approval-manifest",
        headers=scene.auth("reviewer-a", scene.tenant),
        params=[("channel_account_ids", str(account)) for account in accounts],
    )
    assert view.status_code == 200, view.text
    body: dict[str, Any] = view.json()
    return body


def publication_body(approved: dict[str, Any], account: UUID) -> dict[str, object]:
    image = approved["asset_id"]
    body: dict[str, object] = {
        "creative_id": approved["creative_id"],
        "creative_version": 1,
        "approval_id": approved["approval_id"],
        "approval_manifest_hash": approved["manifest_sha256"],
        "channel_account_id": str(account),
        "content_type": "text" if image is None else "image",
        "publish_now": True,
    }
    if image is not None:
        body["asset_id"] = image
    return body


async def drive(
    scene: Scene, connection: AsyncConnection, publishing: Publishing, *, rounds: int = 6
) -> None:
    # The worker, again and again with each step's wait come due, until nothing is left.
    for _ in range(rounds):
        await due_now(connection, scene.world)
        if await scene.run(publishing=publishing) == 0:
            return


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
