"""Validation-only creatives (NRC-40) through the real API, Postgres and RLS.

Validators that main does not have yet (NRC-8 image, NRC-9 video, cross-media) and NRC-11's
correction engine are replaced only where a test says so, by SIMULATED fakes defined here.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.deps import ContextProviderDep, ContextTimeoutDep, SettingsDep
from app.api.routes.client_creatives import get_validation_only_ports
from app.models import (
    Asset,
    ClientCreativeMedia,
    ClientCreativeVersion,
    CorrectionProposal,
    CreditReservation,
    Job,
    MediaUpload,
    MembershipStudy,
    OutboxEvent,
    Study,
    UsageEvent,
)
from app.models.enums import IdentifiablePerson, Outcome, UploadPurpose, UploadState
from app.models.validation_only import ComponentKind, ComponentStatus, ProposalTarget
from app.schemas.validations import Finding
from app.services.providers.higgsfield import HiggsfieldProvider
from app.services.providers.simulator import SimulatedImageProvider
from app.services.validation_only.captions import CAPTION_JOB_KIND
from app.services.validation_only.components import default_validators
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    CorrectionEngine,
    CorrectionsUnavailable,
    ProposedCorrection,
    RegenerationHandoff,
    RegenerationHandoffRequest,
    UnavailableCorrectionEngine,
    UnavailableRegenerationHandoff,
    ValidationOnlyPorts,
    ValidationSubject,
)
from app.services.validations import VALIDATION_RUN_EVENT
from tests.conftest import (
    AuthHeaders,
    World,
    as_tenant_owner,
    bind_test_tenant,
    count_rows,
    store_validations,
    worker_sessions,
)

API = "/v1/marketing/client-creatives"
CLEAN = "Learn about a research study near you. Taking part is voluntary."
RISKY = "Guaranteed results with this new drug. Learn more today."
NO_DISCLOSURE = "Learn about a study near you."
# What the NRC-3 probe records for a READY H.264/AAC clip (app.services.video_probe).
VIDEO_PROBE: Final[Mapping[str, object]] = MappingProxyType(
    {
        "duration_ms": 15_000,
        "frame_rate": Decimal("30.000"),
        "container": "mp4",
        "video_codec": "h264",
        "audio_codec": "aac",
        "has_audio": True,
        "inspector": "ffprobe",
        "inspector_version": "7.1",
    }
)
TABLES = (
    "client_creatives",
    "client_creative_versions",
    "client_creative_media",
    "validation_reports",
    "correction_proposals",
    "usage_events",
    "client_creative_replays",
)


# ---- SIMULATED stand-ins for validators and engines that are not in main.


@dataclass
class ScriptedValidator:
    """SIMULATED validator (NRC-8/NRC-9 stand-in): answers the scripted results in turn."""

    component: ComponentKind
    script: list[ComponentResult]
    calls: int = 0

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Any,
        previous: ComponentResult | None,
    ) -> ComponentResult:
        self.calls += 1
        return self.script[min(self.calls, len(self.script)) - 1]


def _completed(kind: ComponentKind, text_read: str | None = None) -> ComponentResult:
    return ComponentResult(
        component=kind,
        status=ComponentStatus.COMPLETED,
        outcome=Outcome.PASS,
        extracted_text=text_read,
        provider="simulated",
    )


@dataclass
class FakeCorrections:
    """SIMULATED NRC-11: proposes what the test scripts; may render overlays into an asset."""

    make: Callable[[ValidationSubject], list[ProposedCorrection]]
    rendered_asset: UUID | None = None
    name: str = "simulated-nrc11"
    available: bool = True
    proposed: list[int] = field(default_factory=list)

    async def propose(
        self, db: AsyncSession, subject: ValidationSubject, findings: Sequence[Finding]
    ) -> list[ProposedCorrection]:
        self.proposed.append(subject.version)
        return self.make(subject)

    async def apply_to_media(
        self, db: AsyncSession, subject: ValidationSubject, correction: ProposedCorrection
    ) -> UUID:
        if self.rendered_asset is None:
            raise CorrectionsUnavailable("SIMULATED engine cannot render this")
        return self.rendered_asset


@dataclass
class FakeHandoff:
    """SIMULATED generation handoff: records the opt-in, starts nothing."""

    available: bool = True
    started: list[RegenerationHandoffRequest] = field(default_factory=list)

    async def start(self, db: AsyncSession, request: RegenerationHandoffRequest) -> UUID:
        self.started.append(request)
        return uuid4()


def caption_fix(subject: ValidationSubject) -> list[ProposedCorrection]:
    return [
        ProposedCorrection(
            target=ProposalTarget.CAPTION,
            reason="Add the required research and voluntary disclosure.",
            rule_id="REC-07",
            original_text=subject.caption,
            proposed_text=CLEAN,
        ),
        ProposedCorrection(
            target=ProposalTarget.CAPTION,
            reason="Alternative wording.",
            rule_id="REC-07",
            original_text=subject.caption,
            proposed_text=f"{CLEAN} Ask us how.",
        ),
    ]


def overlay_fix(subject: ValidationSubject) -> list[ProposedCorrection]:
    return [
        ProposedCorrection(
            target=ProposalTarget.IMAGE_OVERLAY,
            reason="SIMULATED: overlay text lacks the disclosure.",
            media_position=0,
            original_text="Join now",
            proposed_text="Join our research study. Taking part is voluntary.",
        )
    ]


@dataclass
class Ports:
    validators: dict[ComponentKind, ComponentValidator] = field(default_factory=dict)
    corrections: CorrectionEngine = field(default_factory=UnavailableCorrectionEngine)
    regeneration: RegenerationHandoff = field(default_factory=UnavailableRegenerationHandoff)


@pytest.fixture
def ports() -> Ports:
    return Ports()


def _media_checks_pass(ports: Ports) -> None:
    # SIMULATED image and cross-media checks that pass, so only the pins decide readiness.
    for kind in (ComponentKind.IMAGE, ComponentKind.CROSS_MEDIA):
        ports.validators[kind] = ScriptedValidator(kind, [_completed(kind)])


@pytest.fixture
def app_overrides(ports: Ports) -> dict[Callable[..., object], Callable[..., object]]:
    async def build(
        context_provider: ContextProviderDep,
        context_timeout: ContextTimeoutDep,
        settings: SettingsDep,
    ) -> ValidationOnlyPorts:
        validators = default_validators(context_provider, context_timeout, settings)
        validators.update(ports.validators)
        return ValidationOnlyPorts(
            validators=validators,
            corrections=ports.corrections,
            regeneration=ports.regeneration,
        )

    return {get_validation_only_ports: build}


# ---- Helpers.


async def _upload(
    connection: AsyncConnection,
    tenant_id: UUID,
    study_id: UUID,
    *,
    mime_type: str = "image/png",
    checksum: str | None = None,
    version_id: str | None = None,
    versioned: bool = True,
) -> UUID:
    # A READY NRC-3 upload and its asset, as the media worker leaves them. A versioned bucket
    # gives every stored object its own version id; versioned=False is a bucket without one.
    # A video carries what the probe found (the assets CHECK video_fields_match_type needs it).
    asset_id = uuid4()
    digest = checksum or uuid4().hex * 2
    s3_version_id = version_id or (f"v-{uuid4().hex}" if versioned else None)
    is_video = mime_type.startswith("video/")
    extension = "mp4" if is_video else "png"
    name = "clip.mp4" if is_video else "poster.png"
    probed = VIDEO_PROBE if is_video else {}
    async with as_tenant_owner(connection, tenant_id):
        await connection.execute(
            insert(MediaUpload).values(
                id=asset_id,
                tenant_id=tenant_id,
                study_id=study_id,
                purpose=UploadPurpose.CREATIVE_MEDIA,
                state=UploadState.READY,
                name=name,
                declared_mime_type=mime_type,
                declared_size_bytes=2048,
                declared_checksum_sha256=digest,
                bucket="nrc-test-media",
                s3_key=f"uploads/{asset_id}.{extension}",
                s3_version_id=s3_version_id,
                upload_url_expires_at=datetime(2026, 12, 1, tzinfo=UTC),
                identifiable_person=IdentifiablePerson.NO,
                created_by="creator-a",
                **probed,
            )
        )
        await connection.execute(
            insert(Asset).values(
                id=asset_id,
                tenant_id=tenant_id,
                study_id=study_id,
                upload_id=asset_id,
                name=name,
                origin="uploaded",
                bucket="nrc-test-media",
                s3_key=f"uploads/{asset_id}.{extension}",
                s3_version_id=s3_version_id,
                mime_type=mime_type,
                width_px=1080,
                height_px=1080,
                size_bytes=2048,
                checksum_sha256=digest,
                created_by="creator-a",
                **probed,
            )
        )
    return asset_id


async def _create(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    study_id: UUID,
    *,
    caption: str | None = CLEAN,
    media: list[UUID] | None = None,
    sub: str = "creator-a",
    key: str | None = None,
    post_format: str = "feed_image",
) -> httpx.Response:
    body: dict[str, Any] = {
        "study_id": str(study_id),
        "language": "en",
        "channel": "facebook",
        "post_format": post_format,
        "media_asset_ids": [str(asset) for asset in media or []],
    }
    if caption is not None:
        body["caption"] = caption
    return await client.post(
        API, headers=auth(sub, tenant_id, **{"Idempotency-Key": key or uuid4().hex}), json=body
    )


async def _created(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **kwargs: Any
) -> dict[str, Any]:
    response = await _create(client, auth, world.a.tenant_id, world.a.study_id, **kwargs)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    version: int = 1,
    *,
    sub: str = "creator-a",
    key: str | None = None,
) -> httpx.Response:
    return await client.post(
        f"{API}/{creative_id}/validation-reports",
        headers=auth(sub, tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json={"version": version},
    )


async def _reported(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    creative_id: str,
    version: int = 1,
    *,
    connection: AsyncConnection | None = None,
) -> dict[str, Any]:
    # With connection: settled by the worker's caption job first (see _settled).
    response = await _report(client, auth, world.a.tenant_id, creative_id, version)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    if connection is None:
        return body
    return await _settled(client, auth, world, connection, body)


async def _settled(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    report: dict[str, Any],
) -> dict[str, Any]:
    # A caption is checked by the worker's NRC-7 caption validation job: run the queued jobs on
    # the worker's sessions, then refresh the report. A settled report is returned as it is.
    if report["state"] != "RUNNING":
        return report
    await store_validations(worker_sessions(connection))
    response = await _post(
        client,
        auth,
        world,
        f"{report['creative_id']}/validation-reports/{report['report_id']}/refresh",
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _components(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {component["component"]: component for component in report["components"]}


def _blockers(report: dict[str, Any]) -> set[tuple[str, str | None]]:
    return {(blocker["code"], blocker["component"]) for blocker in report["blockers"]}


async def _get(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, path: str
) -> dict[str, Any]:
    response = await client.get(f"{API}/{path}", headers=auth("creator-a", world.a.tenant_id))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    key: str | None = None,
    if_match: str | None = None,
    sub: str = "creator-a",
) -> httpx.Response:
    headers = auth(sub, world.a.tenant_id, **{"Idempotency-Key": key or uuid4().hex})
    if if_match is not None:
        headers["If-Match"] = if_match
    return await client.post(f"{API}/{path}", headers=headers, json=body or {})


async def _usage(connection: AsyncConnection, tenant_id: UUID) -> list[tuple[str, str]]:
    await bind_test_tenant(connection, tenant_id)
    rows = await connection.execute(
        select(UsageEvent.category, UsageEvent.provider).order_by(UsageEvent.created_at)
    )
    return [(str(category), provider) for category, provider in rows]


# ---- Entry and the combined report.


async def test_caption_only_passes_without_generation_or_social_account(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _created(client, auth, world)
    report = await _reported(client, auth, world, created["id"], connection=connection)

    assert created["origin"] == "CLIENT_UPLOAD"
    assert created["workflow_mode"] == "VALIDATION_ONLY"
    assert created["current"]["change"] == "INITIAL"
    assert created["content_status"] == "NOT_VALIDATED"
    assert report["state"] == "SUCCEEDED"
    assert report["outcome"] == "PASS"
    assert report["ready_for_approval"] is True
    assert report["blockers"] == []
    assert report["content_sha256"] == created["current"]["content_sha256"]
    components = _components(report)
    assert components["caption"]["status"] == "COMPLETED"
    assert components["disclosures"]["outcome"] == "PASS"
    assert {components[kind]["status"] for kind in ("image", "video", "cross_media")} == {
        "NOT_APPLICABLE"
    }
    usage = await _usage(connection, world.a.tenant_id)
    assert {category for category, _ in usage} == {"validation"}


async def test_a_passing_report_is_not_an_approval(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _created(client, auth, world)
    report = await _reported(client, auth, world, created["id"], connection=connection)
    creative = await _get(client, auth, world, created["id"])
    # The id is not a generation creative: nothing downstream (generation, export) accepts it.
    as_draft = await client.get(
        f"/v1/marketing/creatives/{created['id']}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert report["outcome"] == "PASS"
    assert report["approval_status"] == "NOT_REQUESTED"
    assert creative["content_status"] == "READY_FOR_APPROVAL"
    assert creative["approval_status"] == "NOT_REQUESTED"
    assert creative["latest_report"]["report_id"] == report["report_id"]
    assert as_draft.status_code == 404


async def test_uploaded_image_is_not_available_while_image_validation_is_off(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])

    report = await _reported(client, auth, world, created["id"], connection=connection)

    components = _components(report)
    assert created["current"]["media"][0]["asset_id"] == str(asset)
    # IMAGE_VALIDATION_MODE is off by default: the image is never checked, so never passed.
    assert components["image"]["status"] == "NOT_AVAILABLE"
    assert "IMAGE_VALIDATION_MODE=off" in components["image"]["detail"]
    assert components["image"]["media_checks"] == []
    assert components["cross_media"]["status"] == "NOT_AVAILABLE"
    # The caption alone carries the disclosure, so that component still completes.
    assert components["disclosures"]["outcome"] == "PASS"
    assert report["outcome"] == "NEEDS_REVIEW"
    assert report["ready_for_approval"] is False
    assert {("COMPONENT_NOT_AVAILABLE", "image"), ("COMPONENT_NOT_AVAILABLE", "cross_media")} <= (
        _blockers(report)
    )


async def test_uploaded_video_is_not_available_while_video_validation_is_off(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    # A READY NRC-3 video: never read as an image. VIDEO_VALIDATION_MODE is off by default, so
    # the video is never checked, never passed, and nothing is queued.
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id, mime_type="video/mp4")
    created = await _created(client, auth, world, media=[asset])

    report = await _reported(client, auth, world, created["id"], connection=connection)

    components = _components(report)
    assert created["current"]["media"][0]["kind"] == "video"
    assert components["video"]["mandatory"] is True
    assert components["video"]["status"] == "NOT_AVAILABLE"
    assert components["video"]["outcome"] is None
    assert "VIDEO_VALIDATION_MODE=off" in components["video"]["detail"]
    assert components["video"]["media_checks"] == []
    assert components["image"]["mandatory"] is False
    assert components["image"]["status"] == "NOT_APPLICABLE"
    assert report["outcome"] == "NEEDS_REVIEW"
    assert report["ready_for_approval"] is False
    blockers = _blockers(report)
    assert {("COMPONENT_NOT_AVAILABLE", "video"), ("COMPONENT_NOT_AVAILABLE", "cross_media")} <= (
        blockers
    )
    assert ("COMPONENT_NOT_AVAILABLE", "image") not in blockers
    # The video's text was never read, so the caption can't be read with it.
    cross = components["cross_media"]
    assert (cross["status"], cross["outcome"]) == ("NOT_AVAILABLE", None)
    assert "VIDEO_VALIDATION_MODE=off" in cross["detail"]
    await bind_test_tenant(connection, world.a.tenant_id)
    video_jobs = await connection.execute(select(Job.id).where(Job.kind == "video_validation"))
    assert video_jobs.all() == []


async def test_image_without_caption_cannot_confirm_the_disclosure(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, caption=None, media=[asset])

    report = await _reported(client, auth, world, created["id"])

    components = _components(report)
    assert components["caption"]["status"] == "NOT_APPLICABLE"
    assert components["cross_media"]["status"] == "NOT_APPLICABLE"
    assert components["disclosures"]["status"] == "NOT_AVAILABLE"
    assert report["outcome"] == "NEEDS_REVIEW"


async def test_extraction_failure_is_visible_and_never_passes(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    ports.validators[ComponentKind.IMAGE] = ScriptedValidator(
        ComponentKind.IMAGE,
        [
            ComponentResult(
                component=ComponentKind.IMAGE,
                status=ComponentStatus.EXTRACTION_FAILED,
                detail="SIMULATED: the image text could not be read.",
            )
        ],
    )
    ports.validators[ComponentKind.CROSS_MEDIA] = ScriptedValidator(
        ComponentKind.CROSS_MEDIA, [_completed(ComponentKind.CROSS_MEDIA)]
    )
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])

    report = await _reported(client, auth, world, created["id"], connection=connection)

    assert _components(report)["image"]["status"] == "EXTRACTION_FAILED"
    assert ("EXTRACTION_FAILED", "image") in _blockers(report)
    assert report["outcome"] == "NEEDS_REVIEW"
    assert report["ready_for_approval"] is False


async def test_report_waits_for_a_pending_component_and_refresh_completes_it(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    image = ScriptedValidator(
        ComponentKind.IMAGE,
        [
            ComponentResult(component=ComponentKind.IMAGE, status=ComponentStatus.PENDING),
            _completed(ComponentKind.IMAGE, text_read="POSTER TEXT"),
        ],
    )
    cross = ScriptedValidator(ComponentKind.CROSS_MEDIA, [_completed(ComponentKind.CROSS_MEDIA)])
    ports.validators.update({ComponentKind.IMAGE: image, ComponentKind.CROSS_MEDIA: cross})
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])

    running = await _reported(client, auth, world, created["id"])
    checking = await _get(client, auth, world, created["id"])
    await store_validations(worker_sessions(connection))
    refreshed = await _post(
        client, auth, world, f"{created['id']}/validation-reports/{running['report_id']}/refresh"
    )

    assert running["state"] == "RUNNING"
    assert running["outcome"] is None
    assert ("COMPONENT_PENDING", "image") in _blockers(running)
    assert checking["content_status"] == "CHECKING"
    assert refreshed.status_code == 200, refreshed.text
    done = refreshed.json()
    assert done["state"] == "SUCCEEDED"
    assert done["outcome"] == "PASS"
    assert done["ready_for_approval"] is True
    # The cross-media result settled in the first run and was not run again; the caption's came
    # from its job.
    assert (image.calls, cross.calls) == (2, 1)
    assert _components(done)["caption"]["validation_run_id"] is not None


async def test_missing_study_context_needs_review(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    study_id = uuid4()
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            insert(Study).values(
                id=study_id, tenant_id=world.a.tenant_id, title="[SYNTHETIC] No snapshot"
            )
        )
        await connection.execute(
            insert(MembershipStudy).values(
                tenant_id=world.a.tenant_id, user_sub="creator-a", study_id=study_id
            )
        )
    response = await _create(client, auth, world.a.tenant_id, study_id)
    assert response.status_code == 201, response.text

    report = await _reported(client, auth, world, response.json()["id"])

    assert response.json()["current"]["study_snapshot_version"] is None
    assert report["outcome"] == "NEEDS_REVIEW"
    assert ("STUDY_CONTEXT_MISSING", None) in _blockers(report)
    assert report["ready_for_approval"] is False
    # A job pins the snapshot it checks against: without one, the phrase checks ran here.
    assert _components(report)["caption"]["job_id"] is None
    await bind_test_tenant(connection, world.a.tenant_id)
    assert await count_rows(connection, Job) == 0


async def test_missing_rules_are_visible_and_block(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # Tenant B has no active policy.
    response = await _create(client, auth, world.b.tenant_id, world.b.study_id, sub="creator-b")
    report = await _report(client, auth, world.b.tenant_id, response.json()["id"], sub="creator-b")

    body = report.json()
    assert report.status_code == 201, report.text
    assert _components(body)["caption"]["status"] == "RULES_MISSING"
    assert {("RULES_MISSING", "caption"), ("RULES_MISSING", "disclosures")} <= _blockers(body)
    assert body["outcome"] == "NEEDS_REVIEW"
    assert body["policy_bundle_version"] is None


async def test_failing_caption_fails_the_combined_report(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _created(client, auth, world, caption=RISKY)

    report = await _reported(client, auth, world, created["id"], connection=connection)

    assert report["outcome"] == "FAIL"
    assert ("OUTCOME_FAIL", None) in _blockers(report)
    rules = {finding["rule_id"] for finding in _components(report)["caption"]["findings"]}
    assert {"REC-03", "REC-04", "REC-07"} <= rules
    assert _components(report)["disclosures"]["outcome"] == "FAIL"


# ---- Input checks, isolation, idempotency and stale versions.


@pytest.mark.parametrize(
    ("change", "location"),
    [
        ({"caption": None, "media_asset_ids": []}, "body"),
        ({"post_format": "story"}, "post_format"),
        ({"prompt": "make an image"}, "prompt"),
    ],
)
async def test_rejects_invalid_entries(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    change: dict[str, Any],
    location: str,
) -> None:
    body = {
        "study_id": str(world.a.study_id),
        "language": "en",
        "channel": "facebook",
        "post_format": "feed_image",
        "caption": CLEAN,
        **change,
    }
    response = await client.post(
        API,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"


async def test_feed_image_takes_one_media_item(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    first = await _upload(connection, world.a.tenant_id, world.a.study_id)
    second = await _upload(connection, world.a.tenant_id, world.a.study_id)

    response = await _create(
        client, auth, world.a.tenant_id, world.a.study_id, media=[first, second]
    )

    assert response.status_code == 422


async def test_story_image_takes_one_media_item(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    first = await _upload(connection, world.a.tenant_id, world.a.study_id)
    second = await _upload(connection, world.a.tenant_id, world.a.study_id)

    one = await _create(
        client, auth, world.a.tenant_id, world.a.study_id, media=[first], post_format="story_image"
    )
    two = await _create(
        client,
        auth,
        world.a.tenant_id,
        world.a.study_id,
        media=[first, second],
        post_format="story_image",
    )

    assert one.status_code == 201, one.text
    assert two.status_code == 422


async def test_only_uploads_of_the_same_visible_study_are_accepted(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    other_study = await _upload(connection, world.a.tenant_id, world.a.closed_study_id)
    other_tenant = await _upload(connection, world.b.tenant_id, world.b.study_id)

    wrong_study = await _create(
        client, auth, world.a.tenant_id, world.a.study_id, media=[other_study]
    )
    foreign = await _create(client, auth, world.a.tenant_id, world.a.study_id, media=[other_tenant])
    foreign_study = await _create(client, auth, world.a.tenant_id, world.b.study_id)

    assert wrong_study.status_code == 404
    assert wrong_study.json()["details"] == {"asset_id": str(other_study)}
    assert foreign.status_code == 404
    assert foreign_study.status_code == 404


async def test_other_tenant_cannot_see_or_change_a_creative(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _created(client, auth, world)
    report = await _reported(client, auth, world, created["id"])
    creative_id = created["id"]
    b = world.b.tenant_id

    def headers(**extra: str) -> dict[str, str]:
        return auth("creator-b", b, **{"Idempotency-Key": uuid4().hex}, **extra)

    responses = [
        await client.get(f"{API}/{creative_id}", headers=headers()),
        await client.get(f"{API}/{creative_id}/versions/1", headers=headers()),
        await client.get(
            f"{API}/{creative_id}/validation-reports/{report['report_id']}", headers=headers()
        ),
        await client.get(f"{API}/{creative_id}/correction-proposals", headers=headers()),
        await client.post(
            f"{API}/{creative_id}/validation-reports", headers=headers(), json={"version": 1}
        ),
        await client.post(
            f"{API}/{creative_id}/versions",
            headers=headers(**{"If-Match": '"1"'}),
            json={"caption": RISKY},
        ),
        # Tenant A's creative id under tenant A's header, but creator-b is not a member there.
        await client.get(f"{API}/{creative_id}", headers=auth("creator-b", world.a.tenant_id)),
    ]

    assert [response.status_code for response in responses] == [404] * 6 + [403]


async def test_reviewer_can_validate_but_not_create(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _created(client, auth, world)

    create = await _create(client, auth, world.a.tenant_id, world.a.study_id, sub="reviewer-a")
    report = await _report(client, auth, world.a.tenant_id, created["id"], sub="reviewer-a")

    assert create.status_code == 403
    assert report.status_code == 201


async def test_duplicate_commands_replay_and_a_reused_key_is_rejected(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    first = await _create(client, auth, world.a.tenant_id, world.a.study_id, key="nrc40-create-1")
    again = await _create(client, auth, world.a.tenant_id, world.a.study_id, key="nrc40-create-1")
    other = await _create(
        client, auth, world.a.tenant_id, world.a.study_id, caption=RISKY, key="nrc40-create-1"
    )
    creative_id = first.json()["id"]
    report = await _report(client, auth, world.a.tenant_id, creative_id, key="nrc40-report-1")
    report_again = await _report(client, auth, world.a.tenant_id, creative_id, key="nrc40-report-1")

    assert again.status_code == 201
    assert again.json()["id"] == creative_id
    assert again.headers["Idempotent-Replayed"] == "true"
    assert other.status_code == 409
    assert other.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert report_again.json()["report_id"] == report.json()["report_id"]
    assert report_again.headers["Idempotent-Replayed"] == "true"
    await bind_test_tenant(connection, world.a.tenant_id)
    assert await count_rows(connection, ClientCreativeVersion) == 1


async def test_stale_versions_are_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _created(client, auth, world, caption=RISKY)
    creative_id = created["id"]
    replaced = await _post(
        client, auth, world, f"{creative_id}/versions", {"caption": CLEAN}, if_match='"1"'
    )

    stale_report = await _report(client, auth, world.a.tenant_id, creative_id, 1)
    stale_replace = await _post(
        client, auth, world, f"{creative_id}/versions", {"caption": RISKY}, if_match='"1"'
    )
    no_if_match = await _post(client, auth, world, f"{creative_id}/versions", {"caption": RISKY})

    assert replaced.status_code == 201, replaced.text
    assert stale_report.status_code == 412
    assert stale_report.json()["details"] == {"current_version": 2}
    assert stale_replace.status_code == 412
    assert no_if_match.status_code == 428


# ---- Manual replacement, corrections and the safe outcomes.


async def test_manual_replacement_keeps_the_original_and_invalidates_its_report(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    first_image = await _upload(connection, world.a.tenant_id, world.a.study_id)
    second_image = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, caption=RISKY, media=[first_image])
    creative_id = created["id"]
    old_report = await _reported(client, auth, world, creative_id)

    response = await _post(
        client,
        auth,
        world,
        f"{creative_id}/versions",
        {"caption": CLEAN, "media_asset_ids": [str(second_image)], "note": "New poster"},
        if_match='"1"',
    )

    assert response.status_code == 201, response.text
    replaced = response.json()
    assert response.headers["ETag"] == '"2"'
    assert replaced["current"]["change"] == "MANUAL_REPLACEMENT"
    assert replaced["current"]["parent_version"] == 1
    assert replaced["current"]["media"][0]["asset_id"] == str(second_image)
    assert replaced["latest_report"]["creative_version"] == 2
    original = await _get(client, auth, world, f"{creative_id}/versions/1")
    assert original == created["current"]
    stale = await _get(
        client, auth, world, f"{creative_id}/validation-reports/{old_report['report_id']}"
    )
    assert stale["is_current"] is False
    assert stale["invalidation_reason"] == "CONTENT_CHANGED: version 2 replaced it."


async def test_corrections_are_unavailable_without_nrc11(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    report = await _reported(client, auth, world, created["id"])

    listed = await _get(client, auth, world, f"{created['id']}/correction-proposals")
    requested = await _post(client, auth, world, f"{created['id']}/correction-proposals")

    assert report["corrections_available"] is False
    assert listed["available"] is False
    assert listed["items"] == []
    assert requested.status_code == 501
    assert requested.json()["code"] == "CORRECTIONS_NOT_AVAILABLE"


async def test_accepting_a_correction_keeps_the_original_and_revalidates(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    ports.corrections = FakeCorrections(caption_fix)
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    creative_id = created["id"]
    old_report = await _reported(client, auth, world, creative_id, connection=connection)
    proposals = await _post(client, auth, world, f"{creative_id}/correction-proposals")
    assert proposals.status_code == 201, proposals.text
    items = proposals.json()["items"]
    (chosen,) = [item for item in items if item["proposed_text"] == CLEAN]
    (other,) = [item for item in items if item["proposed_text"] != CLEAN]

    accepted = await _post(
        client,
        auth,
        world,
        f"{creative_id}/correction-proposals/{chosen['proposal_id']}/accept",
        {"note": "Use the study wording"},
        key="nrc40-accept-1",
        if_match='"1"',
    )
    replay = await _post(
        client,
        auth,
        world,
        f"{creative_id}/correction-proposals/{chosen['proposal_id']}/accept",
        {"note": "Use the study wording"},
        key="nrc40-accept-1",
        if_match='"1"',
    )
    again = await _post(
        client,
        auth,
        world,
        f"{creative_id}/correction-proposals/{chosen['proposal_id']}/accept",
        if_match='"2"',
    )
    superseded = await _post(
        client,
        auth,
        world,
        f"{creative_id}/correction-proposals/{other['proposal_id']}/accept",
        if_match='"1"',
    )

    assert old_report["outcome"] == "FAIL"
    diff = chosen["diff"]
    assert "".join(op["text"] for op in diff if op["op"] != "insert") == NO_DISCLOSURE
    assert "".join(op["text"] for op in diff if op["op"] != "delete") == CLEAN
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["proposal"]["status"] == "ACCEPTED"
    assert body["proposal"]["result_version"] == 2
    assert body["creative"]["current"]["change"] == "CORRECTION_ACCEPTED"
    assert body["creative"]["current"]["correction_proposal_id"] == chosen["proposal_id"]
    assert body["creative"]["current"]["caption"] == CLEAN
    assert body["report"]["creative_version"] == 2
    # The new version's caption goes to its own caption job; settled, the report passes.
    assert body["report"]["state"] == "RUNNING"
    revalidated = await _settled(client, auth, world, connection, body["report"])
    assert revalidated["outcome"] == "PASS"
    assert body["report"]["content_sha256"] == body["creative"]["current"]["content_sha256"]
    original = await _get(client, auth, world, f"{creative_id}/versions/1")
    assert original["caption"] == NO_DISCLOSURE
    assert original["content_sha256"] == created["current"]["content_sha256"]
    old = await _get(
        client, auth, world, f"{creative_id}/validation-reports/{old_report['report_id']}"
    )
    assert old["invalidated_at"] is not None
    assert replay.status_code == 200
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["report"]["report_id"] == body["report"]["report_id"]
    assert again.status_code == 409
    assert again.json()["details"] == {"status": "ACCEPTED"}
    assert superseded.status_code == 409
    assert superseded.json()["details"] == {"status": "SUPERSEDED"}
    assert {category for category, _ in await _usage(connection, world.a.tenant_id)} == {
        "validation",
        "correction",
    }


async def test_rejecting_a_correction_changes_nothing(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    ports: Ports,
    connection: AsyncConnection,
) -> None:
    engine = FakeCorrections(caption_fix)
    ports.corrections = engine
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    await _reported(client, auth, world, created["id"], connection=connection)
    items = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ]
    asked_again = await _post(client, auth, world, f"{created['id']}/correction-proposals")
    path = f"{created['id']}/correction-proposals/{items[0]['proposal_id']}"

    rejected = await _post(client, auth, world, f"{path}/reject", {"note": "Keep ours"})
    twice = await _post(client, auth, world, f"{path}/reject")
    creative = await _get(client, auth, world, created["id"])

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert rejected.json()["decided_by"] == "creator-a"
    assert twice.status_code == 409
    assert creative["version"] == 1
    # The engine is asked once per report; asking again lists what it proposed.
    assert engine.proposed == [1]
    assert {item["proposal_id"] for item in asked_again.json()["items"]} == {
        item["proposal_id"] for item in items
    }


async def test_picture_repair_offers_safe_options_and_changes_nothing(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    def repairs(subject: ValidationSubject) -> list[ProposedCorrection]:
        return [
            ProposedCorrection(
                target=ProposalTarget.IMAGE_REPAIR,
                reason="SIMULATED: the image implies a cure.",
                media_position=0,
            ),
            ProposedCorrection(
                target=ProposalTarget.IMAGE_OVERLAY,
                reason="SIMULATED: overlay text lacks the disclosure.",
                media_position=0,
                original_text="Join now",
                proposed_text="Join our research study. Taking part is voluntary.",
            ),
        ]

    ports.corrections = FakeCorrections(repairs)
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])
    await _reported(client, auth, world, created["id"], connection=connection)
    items = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ]
    (repair,) = [item for item in items if item["target"] == "image_repair"]
    (overlay,) = [item for item in items if item["target"] == "image_overlay"]

    responses = [
        await _post(
            client,
            auth,
            world,
            f"{created['id']}/correction-proposals/{item['proposal_id']}/accept",
            if_match='"1"',
        )
        for item in (repair, overlay)
    ]
    after = await _get(client, auth, world, created["id"])
    listed = await _get(client, auth, world, f"{created['id']}/correction-proposals")

    assert repair["automated_edit_supported"] is False
    for response in responses:
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "AUTOMATED_EDIT_UNSUPPORTED"
        options = response.json()["details"]["options"]
        assert [option["action"] for option in options] == [
            "MANUAL_REPLACEMENT",
            "PAID_REGENERATION",
        ]
        assert options[1]["requires_opt_in"] is True
        assert options[1]["estimate_max_usd"] == "0.09"
    assert after["version"] == 1
    assert {item["status"] for item in listed["items"]} == {"PROPOSED"}


async def test_rendered_overlay_correction_replaces_only_that_media_item(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    original = await _upload(connection, world.a.tenant_id, world.a.study_id)
    rendered = await _upload(
        connection, world.a.tenant_id, world.a.study_id, version_id="v-rendered"
    )
    ports.corrections = FakeCorrections(overlay_fix, rendered_asset=rendered)
    created = await _created(client, auth, world, media=[original])
    await _reported(client, auth, world, created["id"], connection=connection)
    proposal = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ][0]

    accepted = await _post(
        client,
        auth,
        world,
        f"{created['id']}/correction-proposals/{proposal['proposal_id']}/accept",
        if_match='"1"',
    )

    assert accepted.status_code == 200, accepted.text
    current = accepted.json()["creative"]["current"]
    assert [item["asset_id"] for item in current["media"]] == [str(rendered)]
    assert current["media"][0]["storage_version_id"] == "v-rendered"
    assert current["caption"] == CLEAN
    first = await _get(client, auth, world, f"{created['id']}/versions/1")
    assert [item["asset_id"] for item in first["media"]] == [str(original)]


# ---- Media pins: which upload, which stored object version, which bytes.


async def test_identical_bytes_in_another_upload_are_not_the_checked_content(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    _media_checks_pass(ports)
    same_bytes = "ab" * 32
    first, second = [
        await _upload(
            connection, world.a.tenant_id, world.a.study_id, checksum=same_bytes, version_id="v-1"
        )
        for _ in range(2)
    ]
    created = await _created(client, auth, world, media=[first])
    first_report = await _reported(client, auth, world, created["id"], connection=connection)

    response = await _post(
        client,
        auth,
        world,
        f"{created['id']}/versions",
        {"media_asset_ids": [str(second)]},
        if_match='"1"',
    )

    assert response.status_code == 201, response.text
    replaced = response.json()
    assert first_report["outcome"] == "PASS"
    assert first_report["media"] == created["current"]["media"]
    assert replaced["current"]["media"][0]["checksum_sha256"] == same_bytes
    assert replaced["current"]["content_sha256"] != created["current"]["content_sha256"]
    second_report = await _get(
        client,
        auth,
        world,
        f"{created['id']}/validation-reports/{replaced['latest_report']['report_id']}",
    )
    assert [item["asset_id"] for item in second_report["media"]] == [str(second)]
    assert second_report["content_sha256"] == replaced["current"]["content_sha256"]
    old = await _get(
        client, auth, world, f"{created['id']}/validation-reports/{first_report['report_id']}"
    )
    assert [item["asset_id"] for item in old["media"]] == [str(first)]
    assert old["invalidated_at"] is not None


async def _repin_media_version(
    connection: AsyncConnection, tenant_id: UUID, asset_id: UUID, version: str | None
) -> None:
    # The same asset and bytes, but the stored row now names another object version (or none):
    # what a report checked is no longer what the version holds.
    async with as_tenant_owner(connection, tenant_id):
        await connection.execute(
            update(ClientCreativeMedia)
            .where(ClientCreativeMedia.asset_id == asset_id)
            .values(s3_version_id=version)
        )


@pytest.mark.parametrize("stored_version", ["v-other", None])
async def test_refresh_refuses_a_media_item_with_another_storage_version(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
    stored_version: str | None,
) -> None:
    image = ScriptedValidator(
        ComponentKind.IMAGE,
        [
            ComponentResult(component=ComponentKind.IMAGE, status=ComponentStatus.PENDING),
            _completed(ComponentKind.IMAGE),
        ],
    )
    cross = ScriptedValidator(ComponentKind.CROSS_MEDIA, [_completed(ComponentKind.CROSS_MEDIA)])
    ports.validators.update({ComponentKind.IMAGE: image, ComponentKind.CROSS_MEDIA: cross})
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id, version_id="v-checked")
    created = await _created(client, auth, world, media=[asset])
    running = await _reported(client, auth, world, created["id"])
    await _repin_media_version(connection, world.a.tenant_id, asset, stored_version)

    refreshed = await _post(
        client, auth, world, f"{created['id']}/validation-reports/{running['report_id']}/refresh"
    )
    after = await _get(
        client, auth, world, f"{created['id']}/validation-reports/{running['report_id']}"
    )
    creative = await _get(client, auth, world, created["id"])

    assert running["media"][0]["storage_version_id"] == "v-checked"
    assert refreshed.status_code == 409, refreshed.text
    assert refreshed.json()["code"] == "REPORT_INPUTS_CHANGED"
    assert after["state"] == "RUNNING"
    assert image.calls == 1
    assert creative["content_status"] == "NOT_VALIDATED"


async def test_a_passed_report_does_not_clear_another_storage_version(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    _media_checks_pass(ports)
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id, version_id="v-checked")
    created = await _created(client, auth, world, media=[asset])
    report = await _reported(client, auth, world, created["id"], connection=connection)
    ready = await _get(client, auth, world, created["id"])

    await _repin_media_version(connection, world.a.tenant_id, asset, "v-other")
    after = await _get(client, auth, world, created["id"])

    assert report["outcome"] == "PASS"
    assert ready["content_status"] == "READY_FOR_APPROVAL"
    assert after["content_status"] == "NOT_VALIDATED"
    assert after["latest_report"] is None


async def test_media_without_a_storage_version_is_never_ready_for_approval(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    _media_checks_pass(ports)
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id, versioned=False)
    created = await _created(client, auth, world, media=[asset])

    report = await _reported(client, auth, world, created["id"], connection=connection)

    assert created["current"]["media"][0]["storage_version_id"] is None
    assert report["outcome"] == "NEEDS_REVIEW"
    assert report["ready_for_approval"] is False
    assert ("STORAGE_VERSION_MISSING", "image") in _blockers(report)


async def test_overlay_correction_applies_only_to_the_pinned_media_item(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    checksum = "cd" * 32
    original = await _upload(
        connection, world.a.tenant_id, world.a.study_id, checksum=checksum, version_id="v-checked"
    )
    rendered = await _upload(connection, world.a.tenant_id, world.a.study_id)
    ports.corrections = FakeCorrections(overlay_fix, rendered_asset=rendered)
    created = await _created(client, auth, world, media=[original])
    await _reported(client, auth, world, created["id"], connection=connection)
    proposal = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ][0]
    # The proposal now names another object version of the same upload and bytes.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(update(CorrectionProposal).values(media_s3_version_id="v-other"))

    accepted = await _post(
        client,
        auth,
        world,
        f"{created['id']}/correction-proposals/{proposal['proposal_id']}/accept",
        if_match='"1"',
    )
    creative = await _get(client, auth, world, created["id"])

    assert proposal["media"] == {
        "asset_id": str(original),
        "storage_version_id": "v-checked",
        "checksum_sha256": checksum,
    }
    assert accepted.status_code == 409, accepted.text
    assert accepted.json()["code"] == "CORRECTION_NOT_APPLICABLE"
    assert creative["version"] == 1


# ---- Paid regeneration opt-in and zero generation.


async def test_regeneration_needs_explicit_confirmed_opt_in(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])
    path = f"{created['id']}/regeneration-requests"
    body = {
        "confirm": True,
        "accepted_estimate_max_usd": "0.09",
        "prompt": "A calm clinic waiting room, no people.",
        "media_position": 0,
    }

    estimate = await _get(client, auth, world, f"{created['id']}/regeneration-estimate")
    unconfirmed = await _post(client, auth, world, path, {**body, "confirm": False}, if_match='"1"')
    changed = await _post(
        client, auth, world, path, {**body, "accepted_estimate_max_usd": "0.05"}, if_match='"1"'
    )
    not_wired = await _post(client, auth, world, path, body, if_match='"1"')
    reviewer = await _post(client, auth, world, path, body, if_match='"1"', sub="reviewer-a")
    handoff = FakeHandoff()
    ports.regeneration = handoff
    started = await _post(client, auth, world, path, body, if_match='"1"', key="nrc40-regen-1")
    replay = await _post(client, auth, world, path, body, if_match='"1"', key="nrc40-regen-1")

    assert estimate == {
        "provider": "higgsfield",
        "estimate_max_usd": "0.09",
        "requires_confirmation": True,
        "available": False,
        "unavailable_reason": "Paid regeneration is not available yet. Replace the media by hand.",
    }
    assert unconfirmed.status_code == 422
    assert changed.status_code == 409
    assert changed.json()["details"] == {"estimate_max_usd": "0.09"}
    assert not_wired.status_code == 501
    assert not_wired.json()["code"] == "REGENERATION_NOT_AVAILABLE"
    assert reviewer.status_code == 403
    assert started.status_code == 202, started.text
    assert replay.json()["handoff_ref"] == started.json()["handoff_ref"]
    assert len(handoff.started) == 1
    assert handoff.started[0].media.asset_id == asset
    assert handoff.started[0].media.s3_version_id is not None
    usage = await _usage(connection, world.a.tenant_id)
    assert ("generation", "higgsfield") in usage


async def test_whole_validation_only_flow_makes_no_generation_call_or_job(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def forbid(name: str) -> Callable[..., Any]:
        async def called(*args: object, **kwargs: object) -> None:
            calls.append(name)
            raise AssertionError(f"generation provider called: {name}")

        return called

    for provider in (HiggsfieldProvider, SimulatedImageProvider):
        for method in ("estimate_cost_usd", "submit", "get_status", "fetch_output"):
            monkeypatch.setattr(provider, method, forbid(f"{provider.__name__}.{method}"))
    ports.corrections = FakeCorrections(caption_fix)
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    replacement = await _upload(connection, world.a.tenant_id, world.a.study_id)

    created = await _created(client, auth, world, caption=NO_DISCLOSURE, media=[asset])
    await _reported(client, auth, world, created["id"], connection=connection)
    items = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ]
    (proposal,) = [item for item in items if item["proposed_text"] == CLEAN]
    accepted = await _post(
        client,
        auth,
        world,
        f"{created['id']}/correction-proposals/{proposal['proposal_id']}/accept",
        if_match='"1"',
    )
    replaced = await _post(
        client,
        auth,
        world,
        f"{created['id']}/versions",
        {"media_asset_ids": [str(replacement)]},
        if_match='"2"',
    )
    estimate = await _get(client, auth, world, f"{created['id']}/regeneration-estimate")

    assert accepted.status_code == 200, accepted.text
    assert replaced.status_code == 201, replaced.text
    assert estimate["available"] is False
    assert calls == []
    await bind_test_tenant(connection, world.a.tenant_id)
    # Only NRC-7 caption validation jobs and their events: no generation job, no credits.
    kinds = set(await connection.scalars(select(Job.kind)))
    events = set(await connection.scalars(select(OutboxEvent.event_type)))
    assert (kinds, events) == ({CAPTION_JOB_KIND}, {VALIDATION_RUN_EVENT})
    assert await count_rows(connection, CreditReservation) == 0
    categories = {category for category, _ in await _usage(connection, world.a.tenant_id)}
    assert categories == {"validation", "correction"}


# ---- Idempotent retries answer what was committed, not the current state.


async def _versions(connection: AsyncConnection, tenant_id: UUID) -> int:
    await bind_test_tenant(connection, tenant_id)
    return await count_rows(connection, ClientCreativeVersion)


async def test_a_retried_edit_returns_the_version_it_made_after_a_newer_one(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _created(client, auth, world, caption=RISKY)
    path = f"{created['id']}/versions"
    edit = {"caption": CLEAN}
    first = await _post(client, auth, world, path, edit, key="nrc40-edit-k", if_match='"1"')
    # The response to the edit is lost; someone else makes version 3 meanwhile.
    newer = await _post(client, auth, world, path, {"caption": f"{CLEAN} Ask us."}, if_match='"2"')

    retry = await _post(client, auth, world, path, edit, key="nrc40-edit-k", if_match='"1"')
    other_body = await _post(
        client, auth, world, path, {"caption": RISKY}, key="nrc40-edit-k", if_match='"1"'
    )

    assert first.status_code == 201, first.text
    assert newer.json()["version"] == 3
    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert retry.json()["version"] == 2
    assert retry.json()["current"]["caption"] == CLEAN
    assert retry.headers["ETag"] == '"2"'
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert other_body.status_code == 409
    assert other_body.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await _versions(connection, world.a.tenant_id) == 3


async def test_a_retried_create_returns_the_original_version(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    first = await _create(client, auth, world.a.tenant_id, world.a.study_id, key="nrc40-new-k")
    creative_id = first.json()["id"]
    await _reported(client, auth, world, creative_id)
    edited = await _post(
        client, auth, world, f"{creative_id}/versions", {"caption": RISKY}, if_match='"1"'
    )

    retry = await _create(client, auth, world.a.tenant_id, world.a.study_id, key="nrc40-new-k")

    assert edited.status_code == 201, edited.text
    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert retry.json()["version"] == 1
    assert retry.headers["ETag"] == '"1"'
    assert await _versions(connection, world.a.tenant_id) == 2


async def test_a_retried_report_returns_the_report_as_committed(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _created(client, auth, world)
    first = await _report(client, auth, world.a.tenant_id, created["id"], key="nrc40-report-k")
    await _post(
        client, auth, world, f"{created['id']}/versions", {"caption": RISKY}, if_match='"1"'
    )

    retry = await _report(client, auth, world.a.tenant_id, created["id"], key="nrc40-report-k")
    now = await _get(
        client, auth, world, f"{created['id']}/validation-reports/{first.json()['report_id']}"
    )

    assert first.status_code == 201, first.text
    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert retry.json()["is_current"] is True
    # Reading the report shows its current state; only the retry answers the committed one.
    assert now["is_current"] is False


async def test_a_retried_accept_returns_the_version_it_made_after_a_newer_one(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    ports.corrections = FakeCorrections(caption_fix)
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    await _reported(client, auth, world, created["id"], connection=connection)
    items = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ]
    (chosen,) = [item for item in items if item["proposed_text"] == CLEAN]
    path = f"{created['id']}/correction-proposals/{chosen['proposal_id']}/accept"
    first = await _post(client, auth, world, path, key="nrc40-accept-k", if_match='"1"')
    await _post(
        client, auth, world, f"{created['id']}/versions", {"caption": RISKY}, if_match='"2"'
    )

    retry = await _post(client, auth, world, path, key="nrc40-accept-k", if_match='"1"')

    assert first.status_code == 200, first.text
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert retry.json()["creative"]["version"] == 2
    assert retry.json()["report"]["is_current"] is True
    assert retry.headers["ETag"] == '"2"'
    assert await _versions(connection, world.a.tenant_id) == 3


async def test_a_retried_proposal_request_returns_the_proposals_as_made(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    ports: Ports,
    connection: AsyncConnection,
) -> None:
    engine = FakeCorrections(caption_fix)
    ports.corrections = engine
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    await _reported(client, auth, world, created["id"], connection=connection)
    path = f"{created['id']}/correction-proposals"
    first = await _post(client, auth, world, path, key="nrc40-propose-k")
    proposal_id = first.json()["items"][0]["proposal_id"]
    await _post(client, auth, world, f"{path}/{proposal_id}/reject")
    # Corrections switched off since: the retry still answers what was committed.
    ports.corrections = UnavailableCorrectionEngine()

    retry = await _post(client, auth, world, path, key="nrc40-propose-k")

    assert first.status_code == 201, first.text
    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert {item["status"] for item in retry.json()["items"]} == {"PROPOSED"}
    assert engine.proposed == [1]


async def test_a_retried_reject_returns_the_decision_as_committed(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    ports: Ports,
    connection: AsyncConnection,
) -> None:
    ports.corrections = FakeCorrections(caption_fix)
    created = await _created(client, auth, world, caption=NO_DISCLOSURE)
    await _reported(client, auth, world, created["id"], connection=connection)
    items = (await _post(client, auth, world, f"{created['id']}/correction-proposals")).json()[
        "items"
    ]
    path = f"{created['id']}/correction-proposals/{items[0]['proposal_id']}/reject"
    first = await _post(client, auth, world, path, {"note": "Keep ours"}, key="nrc40-reject-k")

    retry = await _post(client, auth, world, path, {"note": "Keep ours"}, key="nrc40-reject-k")
    other_body = await _post(client, auth, world, path, {"note": "Other"}, key="nrc40-reject-k")

    assert first.status_code == 200, first.text
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert other_body.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_a_retried_regeneration_opt_in_returns_the_original_and_starts_nothing(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    ports: Ports,
) -> None:
    asset = await _upload(connection, world.a.tenant_id, world.a.study_id)
    created = await _created(client, auth, world, media=[asset])
    path = f"{created['id']}/regeneration-requests"
    body = {
        "confirm": True,
        "accepted_estimate_max_usd": "0.09",
        "prompt": "A calm clinic waiting room, no people.",
        "media_position": 0,
    }
    handoff = FakeHandoff()
    ports.regeneration = handoff
    first = await _post(client, auth, world, path, body, key="nrc40-regen-k", if_match='"1"')
    await _post(
        client, auth, world, f"{created['id']}/versions", {"caption": RISKY}, if_match='"1"'
    )
    # The handoff went away since; a retry must neither fail nor start a second generation.
    ports.regeneration = UnavailableRegenerationHandoff()

    retry = await _post(client, auth, world, path, body, key="nrc40-regen-k", if_match='"1"')

    assert first.status_code == 202, first.text
    assert retry.status_code == 202, retry.text
    assert retry.json() == first.json()
    assert retry.json()["creative_version"] == 1
    assert len(handoff.started) == 1
    generation = [
        row for row in await _usage(connection, world.a.tenant_id) if row[0] == "generation"
    ]
    assert len(generation) == 1


# ---- Database guarantees.


async def test_new_tables_force_row_level_security(connection: AsyncConnection) -> None:
    rows = (
        await connection.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,"
                " (SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname"
                "  AND p.policyname = 'tenant_isolation')"
                " FROM pg_class c WHERE c.relname = ANY(:tables)"
            ),
            {"tables": list(TABLES)},
        )
    ).all()

    assert sorted(rows) == sorted((table, True, True, 1) for table in TABLES)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE client_creative_versions SET caption = 'changed'",
        "UPDATE client_creative_media SET position = 5",
        "UPDATE validation_reports SET content_sha256 = 'x'",
        "UPDATE usage_events SET units = 0",
        "UPDATE client_creative_replays SET response = '{}'",
        "DELETE FROM client_creative_replays",
        "UPDATE client_creatives SET study_id = gen_random_uuid()",
        "DELETE FROM client_creative_versions",
        "DELETE FROM validation_reports",
    ],
)
async def test_app_role_cannot_rewrite_history(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    statement: str,
) -> None:
    created = await _created(client, auth, world)
    await _reported(client, auth, world, created["id"])
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied"):
        await connection.execute(text(statement))


async def test_rls_hides_other_tenants_rows(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _created(client, auth, world)
    await _reported(client, auth, world, created["id"])

    await bind_test_tenant(connection, world.b.tenant_id)
    # Table names are the TABLES constants, never input.
    counts = [
        await connection.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
        for table in TABLES
    ]
    await bind_test_tenant(connection, world.a.tenant_id)
    own = await connection.scalar(text("SELECT count(*) FROM client_creatives"))

    assert counts == [0] * len(TABLES)
    assert own == 1
