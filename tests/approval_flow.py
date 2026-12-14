"""Shared steps of the approval tests (NRC-12): a validated creative, its image, its manifest.

Most tests insert image runs directly, as NRC-8 (#36) stores them: a succeeded IMAGE run of the
version, against the active policy, whose input_hash is the asset's checksum and which names the
asset and stored version it checked (validation_runs.asset_id, asset_checksum_sha256,
asset_s3_version_id). tests/test_approval_image_runs.py makes them through #36's worker instead.
"""

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.media_types import IMAGE_EXTENSIONS
from app.models import Asset, ChannelAccount, Job, ValidationRun
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.enums import Channel, ExecutionState, Outcome, ValidationInputKind
from app.schemas.validations import RuleResultValue
from app.services.approval_placement import DispatchPlacement
from app.services.channel_accounts import CAPABILITY_VERSION
from app.services.image_run_pins import ImageRunPin
from tests.conftest import AuthHeaders, SeededTenant, Sessions, store_validations
from tests.social_world import FAKE_TOKEN

API = "/v1/marketing"
CLEAN_PROMPT = "Invite adults with high blood pressure to learn about our research study."
CAPTION = "This is a research study. Taking part is voluntary. Learn about a study near you."
RISKY_PROMPT = "Guaranteed results! Try this new drug for free treatment."
# The image rules of the synthetic policy, and whether each is mandatory.
IMAGE_RULES: Mapping[str, bool] = {"REC-01": True, "REC-04": True, "REC-06": False, "REC-09": True}
REASON = "Checked the image against the approved study materials; it shows no outcome claim."
# The Facebook Page a reviewer approves posts for, and another one: connected Pages of tenant A
# in no social set, so every member sees them (review_accounts adds them).
ACCOUNT_ID = UUID("6f1d2c3b-4a5e-4f60-8b71-92a3b4c5d6e7")
OTHER_ACCOUNT_ID = UUID("0a9b8c7d-6e5f-4a3b-9c2d-1e0f9a8b7c6d")
# Where a dispatch of an approval for ACCOUNT_ID publishes.
PLACEMENT = DispatchPlacement(channel=Channel.FACEBOOK, channel_account_id=ACCOUNT_ID)


def review_accounts(tenant_id: UUID) -> list[ChannelAccount]:
    """ACCOUNT_ID and OTHER_ACCOUNT_ID as connected Facebook Pages of the tenant, for the caller
    to add. Their token is a placeholder, never decrypted."""
    return [
        ChannelAccount(
            id=account_id,
            tenant_id=tenant_id,
            channel=AccountChannel.FACEBOOK,
            provider_account_id=page_id,
            page_id=page_id,
            name=name,
            state=AccountState.CONNECTED,
            token_encrypted=FAKE_TOKEN,
            capability_version=CAPABILITY_VERSION,
            connected_by="admin-a",
            connected_at=datetime(2026, 11, 30, tzinfo=UTC),
        )
        for account_id, page_id, name in (
            (ACCOUNT_ID, "104567890123456", "Synthetic Clinic North"),
            (OTHER_ACCOUNT_ID, "104567890123457", "Synthetic Clinic South"),
        )
    ]


async def create_creative(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    *,
    sub: str = "creator-a",
    prompt: str = CLEAN_PROMPT,
    caption: str | None = CAPTION,
    channel: str = "facebook",
    post_format: str = "feed_image",
) -> dict[str, Any]:
    response = await http.post(
        f"{API}/creatives",
        headers=auth(sub, tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": prompt,
            "caption": caption,
            "language": "en",
            "channel": channel,
            "post_format": post_format,
        },
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def validate(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    version: int,
    kind: str,
    worker: Sessions,
    *,
    sub: str = "creator-a",
) -> str:
    # A brief or caption is a validation job (NRC-7): one worker pass stores its run, unless an
    # equal finished run was reused and the run is already stored.
    response = await http.post(
        f"{API}/validations",
        headers=auth(sub, tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": creative_id, "creative_version": version, "input_kind": kind},
    )
    assert response.status_code == 202, response.text
    await store_validations(worker)
    run_id: str = response.json()["validation_run_id"]
    return run_id


async def edit(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    version: int,
    *,
    sub: str = "creator-a",
    caption: str = f"{CAPTION} Sites near you.",
) -> httpx.Response:
    return await http.patch(
        f"{API}/creatives/{creative_id}",
        headers=auth(sub, tenant_id, **{"If-Match": f'"{version}"'}),
        json={"caption": caption},
    )


def _outcome(results: Mapping[str, RuleResultValue]) -> Outcome:
    # rules.outcome_of for the image rules above.
    unsettled = {RuleResultValue.UNABLE_TO_ASSESS, RuleResultValue.NEEDS_REVIEW}
    outcome = Outcome.PASS
    for rule_id, value in results.items():
        mandatory = IMAGE_RULES[rule_id]
        if value is RuleResultValue.FAIL and mandatory:
            return Outcome.FAIL
        if value is RuleResultValue.FAIL or (value in unsettled and mandatory):
            outcome = Outcome.NEEDS_REVIEW
    return outcome


def image_run(
    tenant: SeededTenant,
    creative_id: str,
    version: int,
    checksum: str,
    *,
    pin: ImageRunPin,
    results: Mapping[str, RuleResultValue] | None = None,
    outcome: Outcome | None = None,
    policy_version: int = 1,
) -> ValidationRun:
    values = {rule_id: RuleResultValue.PASS for rule_id in IMAGE_RULES} | dict(results or {})
    assert tenant.policy_bundle_id is not None
    return ValidationRun(
        id=uuid4(),
        tenant_id=tenant.tenant_id,
        creative_id=UUID(creative_id),
        creative_version=version,
        input_kind=ValidationInputKind.IMAGE,
        state=ExecutionState.SUCCEEDED,
        outcome=_outcome(values) if outcome is None else outcome,
        input_hash=checksum,
        asset_id=pin.asset_id,
        asset_checksum_sha256=checksum,
        asset_s3_version_id=pin.s3_version_id,
        policy_bundle_id=tenant.policy_bundle_id,
        policy_bundle_version=policy_version,
        study_snapshot_version=1,
        result={
            "gates": [],
            "rule_results": [
                {
                    "rule_id": rule_id,
                    "rule_version": 1,
                    "mandatory": IMAGE_RULES[rule_id],
                    "result": value.value,
                    "reason": None,
                }
                for rule_id, value in values.items()
            ],
            "findings": [],
            "coverage_gaps": [],
        },
        created_by="image-validator",
        evaluated_at=datetime.now(UTC),
        # The clock, not now() (one value per test transaction): the latest run is picked by
        # created_at.
        created_at=datetime.now(UTC),
    )


async def image_pin(db: AsyncSession, asset_id: UUID) -> ImageRunPin:
    """The asset and stored object version an image run of this asset checks."""
    version = await db.scalar(select(Asset.s3_version_id).where(Asset.id == asset_id))
    assert version is not None
    return ImageRunPin(asset_id=asset_id, s3_version_id=version)


async def add_image(
    db: AsyncSession,
    tenant: SeededTenant,
    creative_id: str,
    version: int,
    *,
    generated_by: str = "creator-a",
    content: bytes | None = None,
    mime_type: str = "image/png",
) -> tuple[UUID, str]:
    """A generated image of the version (job and asset rows, no object), 1080x1080 in mime_type
    (generation stores Instagram images as JPEG). Returns its id and checksum. The caller's
    session must be bound to the tenant; the caller commits."""
    created_at = datetime.now(UTC)
    checksum = hashlib.sha256(content or uuid4().bytes).hexdigest()
    job = Job(
        tenant_id=tenant.tenant_id,
        kind="image_generation",
        creative_id=UUID(creative_id),
        creative_version=version,
        study_snapshot_id=tenant.snapshot_id,
        study_snapshot_version=1,
        state=ExecutionState.SUCCEEDED,
        max_attempts=1,
        deadline_at=created_at + timedelta(minutes=10),
        created_by=generated_by,
    )
    db.add(job)
    await db.flush()
    asset = Asset(
        tenant_id=tenant.tenant_id,
        creative_id=UUID(creative_id),
        creative_version=version,
        job_id=job.id,
        origin="generated",
        bucket="synthetic-test",
        s3_key=f"synthetic/{uuid4()}.{IMAGE_EXTENSIONS[mime_type]}",
        s3_version_id=uuid4().hex,
        mime_type=mime_type,
        width_px=1080,
        height_px=1080,
        size_bytes=2048,
        checksum_sha256=checksum,
        created_by=generated_by,
        # The clock, not now(): now() is the same for every row of one test transaction, and the
        # newest image of a version is picked by created_at.
        created_at=created_at,
    )
    db.add(asset)
    await db.flush()
    return asset.id, checksum


async def get_manifest(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    *,
    sub: str = "reviewer-a",
    version: int | None = None,
    account: UUID | None = ACCOUNT_ID,
) -> dict[str, Any]:
    params: dict[str, str | int] = {}
    if version is not None:
        params["version"] = version
    if account is not None:
        params["channel_account_id"] = str(account)
    response = await http.get(
        f"{API}/creatives/{creative_id}/approval-manifest",
        headers=auth(sub, tenant_id),
        params=params,
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def decide(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    view: Mapping[str, Any],
    *,
    decision: str = "APPROVE",
    sub: str = "reviewer-a",
    key: str | None = None,
    reason: str | None = None,
    adjudications: list[dict[str, Any]] | None = None,
    gap_acknowledgements: list[dict[str, Any]] | None = None,
    expected_sequence: int | None = None,
    manifest_sha256: str | None = None,
    account: UUID | None = None,
    post_for_ad: bool | None = None,
    irb: Mapping[str, Any] | None = None,
) -> httpx.Response:
    # Decide on what the reviewer was shown (view: a GET approval-manifest body), for the channel
    # account it was loaded with unless account says otherwise.
    body: dict[str, Any] = {
        "creative_id": view["creative_id"],
        "creative_version": view["creative_version"],
        "channel_account_id": view["manifest"]["placement"]["channel_account_id"]
        if account is None
        else str(account),
        "manifest_sha256": manifest_sha256 or view["manifest_sha256"],
        "decision": decision,
        "expected_sequence": view["latest_sequence"]
        if expected_sequence is None
        else expected_sequence,
    }
    if reason is not None:
        body["reason"] = reason
    if adjudications is not None:
        body["adjudications"] = adjudications
    if gap_acknowledgements is not None:
        body["gap_acknowledgements"] = gap_acknowledgements
    # Left out unless given: the web sent neither before NRC-12's post-for-ad question.
    if post_for_ad is not None:
        body["post_for_ad"] = post_for_ad
    if irb is not None:
        body["irb"] = dict(irb)
    return await http.post(
        f"{API}/approvals",
        headers=auth(sub, tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json=body,
    )


async def history(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    *,
    sub: str = "reviewer-a",
    **params: int,
) -> dict[str, Any]:
    response = await http.get(
        f"{API}/creatives/{creative_id}/approvals", headers=auth(sub, tenant_id), params=params
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body
