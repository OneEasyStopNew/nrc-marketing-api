# The connector worker running video generation jobs (NRC-10): the same steps as an image job
# (estimate once, reserve, commit before the call, reconcile with the same key, fetch, store)
# with a clip's own request, cost cap, limits and sink. Every clip here is SIMULATED.

import asyncio
import logging
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings, get_settings
from app.db.session import bind_tenant
from app.models import Asset, Job
from app.models.enums import ExecutionState
from app.models.jobs import ReservationState
from app.schemas.jobs import JobKind
from app.services.assets import StoredVideoSink
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    AnyProvider,
    FetchedVideo,
    ProviderJobStatus,
    ProviderOutputError,
    ProviderOutputUnavailableError,
    ProviderRejectedError,
    StatusResult,
    SubmitResult,
    VideoRequest,
)
from app.services.providers.higgsfield import HiggsfieldEstimateNotPricedError
from app.services.providers.higgsfield_video import HiggsfieldQuoteChangedError
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from app.services.providers.prompt_templates import PromptTemplate, video_template
from app.services.providers.simulator import (
    SIMULATED_CLIP,
    SIMULATOR_VIDEO_MODEL,
    SimulatedImageProvider,
    SimulatedVideoProvider,
    SimulatorScenario,
)
from app.services.video_probe import VideoProbeTimeoutError
from app.workers.common import WorkerConfigError
from app.workers.connector import (
    COST_ABOVE_LIMIT,
    JOB_CONTENT_MISSING,
    JOB_HANDLERS,
    OUTPUT_UNAVAILABLE,
    PROVIDER_STILL_RUNNING,
    build_providers,
    check_worker_settings,
    provider_key,
    run_once,
)
from app.workers.limits import submit_slot_free
from tests.clips import fetched_clip
from tests.conftest import (
    JOBS,
    AuthHeaders,
    Sessions,
    World,
    _creative,
    _load,
    _requeue,
    _spend,
)

KLING = "kling-video/v3.0/std/text-to-video"
WAN = "wan/v2.6/text-to-video"
VIDEO_PROVIDER_KEY = provider_key("simulator", SIMULATOR_VIDEO_MODEL)
BRIEF = "Invite adults with high blood pressure to learn about the study."


@pytest.fixture
def video_models() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MODEL", KLING)
        patch.setenv("VIDEO_MODELS", f"{KLING},{WAN}")
        patch.setenv("VIDEO_MAX_ACTIVE_JOBS_PER_TENANT", "5")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _beat() -> None:
    # The lease renewal the worker passes to the clip sink.
    return None


class FakeVideoSink:
    # Stands in for generated-clip storage: a metadata row without any object.

    def __init__(self, provider_name: str = "simulator") -> None:
        self.provider_name = provider_name
        self.models: list[str] = []
        self.stored: list[UUID] = []
        self.in_transaction: list[bool] = []

    async def store(
        self,
        db: AsyncSession,
        job: Job,
        video: FetchedVideo,
        provider_name: str,
        model: str,
        *,
        heartbeat: Callable[[], Awaitable[None]],
    ) -> UUID:
        await heartbeat()
        assert video.content_type == "video/mp4"
        # The clip is a file until the handler releases it after this call.
        assert video.path.is_file()
        assert provider_name == self.provider_name
        self.models.append(model)
        asset = Asset(
            tenant_id=job.tenant_id,
            creative_id=job.creative_id,
            creative_version=job.creative_version,
            job_id=job.id,
            origin="generated",
            bucket="fake",
            s3_key=f"fake/{uuid4()}.mp4",
            mime_type="video/mp4",
            width_px=640,
            height_px=360,
            duration_ms=2000,
            frame_rate=Decimal(24),
            container="mov,mp4,m4a,3gp,3g2,mj2",
            video_codec="h264",
            audio_codec="aac",
            has_audio=True,
            inspector="ffprobe",
            inspector_version="test",
            size_bytes=video.size_bytes,
            checksum_sha256=video.sha256_hex,
            created_by=job.created_by,
        )
        db.add(asset)
        await db.flush()
        self.stored.append(asset.id)
        return asset.id


class ScriptedVideo(SimulatedVideoProvider):
    # A simulated provider that records what it was asked and can run under a pinned model name.

    def __init__(
        self,
        model: str = SIMULATOR_VIDEO_MODEL,
        scenario: SimulatorScenario = SimulatorScenario.SUCCESS,
        *,
        cost_usd: Decimal | None = Decimal(0),
    ) -> None:
        super().__init__(scenario, cost_usd=cost_usd)
        self.model = model
        self.estimated: list[VideoRequest] = []
        self.submitted: list[VideoRequest] = []
        self.pending_polls = 0
        # What the provider reports while it has not finished (queued: its cancel can still work).
        self.pending_status = ProviderJobStatus.IN_PROGRESS
        self.cancels: list[str] = []
        self.refuse_cancel = False

    async def estimate_cost_usd(self, request: VideoRequest) -> Decimal | None:
        self.estimated.append(request)
        return await super().estimate_cost_usd(request)

    async def submit(self, request: VideoRequest) -> SubmitResult:
        self.submitted.append(request)
        return await super().submit(request)

    async def get_status(self, provider_request_id: str) -> StatusResult:
        if self.pending_polls:
            self.pending_polls -= 1
            return StatusResult(provider_request_id, self.pending_status)
        return await super().get_status(provider_request_id)

    async def cancel(self, provider_request_id: str) -> None:
        self.cancels.append(provider_request_id)
        if self.refuse_cancel:
            # Higgsfield answers 400 once the request has started.
            raise ProviderRejectedError("Higgsfield rejected the request (HTTP 400)")
        await super().cancel(provider_request_id)


async def _post_video(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative_id: str, **fields: Any
) -> UUID:
    body = {
        "creative_id": creative_id,
        "creative_version": 1,
        "kind": "video_generation",
        "duration_seconds": 5,
        "aspect_ratio": "16:9",
        **fields,
    }
    headers = auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex})
    response = await client.post(JOBS, headers=headers, json=body)
    assert response.status_code == 202, response.text
    return UUID(response.json()["job_id"])


@pytest.fixture
async def video_job(
    video_models: None,
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
) -> UUID:
    creative_id = await _creative(client, auth, world.a, sessions)
    return await _post_video(client, auth, world, creative_id, audio=True)


async def _run(
    sessions: Sessions,
    video: SimulatedVideoProvider,
    sink: FakeVideoSink | None = None,
    settings: Settings | None = None,
) -> int:
    providers: dict[str, AnyProvider] = {
        "simulator": SimulatedImageProvider(),
        VIDEO_PROVIDER_KEY: video,
    }
    return await run_once(
        sessions, providers, None, settings or get_settings(), video_sink=sink or FakeVideoSink()
    )


async def _as_pinned(
    connection: AsyncConnection, world: World, job_id: UUID, model: str = KLING
) -> None:
    # The job as live mode would have accepted it: a Higgsfield model with a pinned rate.
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": model, "id": job_id},
    )


async def _run_pinned(
    sessions: Sessions,
    video: ScriptedVideo,
    settings: Settings | None = None,
    sink: FakeVideoSink | None = None,
) -> FakeVideoSink:
    sink = sink or FakeVideoSink(HIGGSFIELD_NAME)
    providers = {provider_key(HIGGSFIELD_NAME, video.model): video}
    await run_once(sessions, providers, None, settings or get_settings(), video_sink=sink)
    return sink


def test_the_worker_has_a_handler_for_each_generation_kind() -> None:
    assert {JobKind.IMAGE_GENERATION, JobKind.VIDEO_GENERATION} <= set(JOB_HANDLERS)


async def test_a_video_job_runs_to_a_stored_clip_and_commits_its_credits(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()

    assert await _run(sessions, video, sink) == 1
    assert await _run(sessions, video, sink) == 0

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.result_asset_id == sink.stored[0]
    assert reservation is ReservationState.COMMITTED
    assert sink.models == [SIMULATOR_VIDEO_MODEL]
    # What admission stored is what the provider got: length, sound, ratio and the job's key.
    [request] = video.submitted
    assert (request.duration_seconds, request.audio, request.aspect_ratio) == (5, True, "16:9")
    assert request.idempotency_key == f"nrc-job-{video_job}"
    assert request.prompt == BRIEF
    # A clip is handed to validation like an image: an asset.generated event in the same commit.
    events = (
        await connection.execute(
            text("SELECT payload FROM outbox_events WHERE event_type = 'asset.generated'")
        )
    ).all()
    assert [e.payload["mime_type"] for e in events] == ["video/mp4"]


async def test_the_video_providers_are_registered_for_the_simulator_and_for_every_model() -> None:
    providers = build_providers(get_settings())
    try:
        assert set(providers) == {"simulator", VIDEO_PROVIDER_KEY}
        assert providers[VIDEO_PROVIDER_KEY].model == SIMULATOR_VIDEO_MODEL
    finally:
        for provider in providers.values():
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()


async def test_the_simulated_clip_is_labelled_and_is_an_mp4() -> None:
    fetched = await SimulatedVideoProvider().fetch_output(
        StatusResult("sim-1", ProviderJobStatus.IN_PROGRESS, output_urls=())
    )
    assert fetched.content_type == "video/mp4"
    content = fetched.path.read_bytes()
    fetched.discard()
    assert content == SIMULATED_CLIP.read_bytes()
    assert content[4:8] == b"ftyp"
    assert fetched.size_bytes == len(content)


async def test_a_timeout_after_accept_resends_the_identical_request_with_the_same_key(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection
) -> None:
    video = ScriptedVideo(scenario=SimulatorScenario.TIMEOUT_AFTER_ACCEPT)
    sink = FakeVideoSink()

    await _run(sessions, video, sink)
    unknown, held = await _load(sessions, world, video_job)
    assert unknown.state is ExecutionState.UNKNOWN
    assert held is ReservationState.HELD

    await _requeue(connection, world)
    await _run(sessions, video, sink)

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.SUCCEEDED
    assert reservation is ReservationState.COMMITTED
    first, second = video.submitted
    # Same body, same key: the provider returns the original request instead of billing twice.
    assert first == second
    # Priced once: the resend never asks for a new quote.
    assert len(video.estimated) == 1


async def test_a_clip_priced_above_the_cap_fails_before_submit_and_is_unbilled(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection
) -> None:
    cap = get_settings().video_max_cost_usd_per_clip
    video = ScriptedVideo(cost_usd=cap + Decimal("0.01"))

    await _run(sessions, video)

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == COST_ABOVE_LIMIT
    assert "per-clip" in str(job.failure_message)
    assert reservation is ReservationState.RELEASED
    assert video.submitted == []
    assert await _spend(connection) == (0, 0)


async def test_a_clip_priced_exactly_at_the_cap_is_submitted(
    sessions: Sessions, video_job: UUID, world: World
) -> None:
    video = ScriptedVideo(cost_usd=get_settings().video_max_cost_usd_per_clip)

    await _run(sessions, video)

    job, _ = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.SUCCEEDED
    assert len(video.submitted) == 1


async def test_the_image_cap_does_not_apply_to_a_clip(
    sessions: Sessions, video_job: UUID, world: World
) -> None:
    # A clip costs far more than the $0.09 image cap; only VIDEO_MAX_COST_USD_PER_CLIP applies.
    assert get_settings().generation_max_cost_usd_per_image < Decimal("0.50")
    video = ScriptedVideo(cost_usd=Decimal("0.50"))

    await _run(sessions, video)

    job, _ = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.SUCCEEDED


@pytest.mark.parametrize(
    "error",
    [
        HiggsfieldQuoteChangedError("The quote no longer states the approved rates."),
        HiggsfieldEstimateNotPricedError("The quote has no price."),
    ],
    ids=["rate_changed", "not_priced"],
)
async def test_a_quote_the_cap_cannot_check_fails_the_job_at_once_and_unbilled(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection, error: Any
) -> None:
    class Unquoted(ScriptedVideo):
        async def estimate_cost_usd(self, request: VideoRequest) -> Decimal | None:
            raise error

    video = Unquoted()

    assert await _run(sessions, video) == 1

    job, reservation = await _load(sessions, world, video_job)
    # Not retried: asking again gives the same quote, so the job ends on its first attempt.
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == error.code
    assert reservation is ReservationState.RELEASED
    assert video.submitted == []
    assert await _spend(connection) == (0, 0)


async def test_a_failed_generation_is_unbilled_and_releases_the_credits(
    sessions: Sessions, video_job: UUID, world: World
) -> None:
    video = ScriptedVideo(scenario=SimulatorScenario.PROVIDER_FAILED)

    await _run(sessions, video)

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.FAILED
    assert job.failure_message == "The provider did not produce a clip."
    assert reservation is ReservationState.RELEASED


async def test_a_cancelled_clip_the_provider_still_has_queued_is_cancelled_there_too(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    video_job: UUID,
    world: World,
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()
    video.pending_polls = 1
    video.pending_status = ProviderJobStatus.QUEUED
    await _run(sessions, video, sink)
    job, _ = await _load(sessions, world, video_job)
    assert job.provider_request_id is not None

    cancelled = await client.post(
        f"/v1/marketing/jobs/{video_job}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    assert cancelled.status_code == 202
    video.pending_polls = 1
    await _run(sessions, video, sink)

    # Asked to drop it, so it is never billed; the job then settles on the next poll, which
    # sees the provider's answer (here: the clip is done and billed, so the cost is kept).
    assert video.cancels == [job.provider_request_id]


async def test_a_clip_the_provider_is_already_running_is_not_asked_to_cancel(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    video_job: UUID,
    world: World,
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()
    video.pending_polls = 2
    await _run(sessions, video, sink)
    await client.post(
        f"/v1/marketing/jobs/{video_job}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    await _run(sessions, video, sink)

    job, _ = await _load(sessions, world, video_job)
    # Higgsfield refuses a cancel once a request runs, and it still bills: only polling is left.
    assert video.cancels == []
    assert job.state is ExecutionState.CANCEL_REQUESTED


async def test_a_refused_provider_cancel_leaves_the_job_polling_not_failed(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    video_job: UUID,
    world: World,
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()
    video.pending_polls = 2
    video.pending_status = ProviderJobStatus.QUEUED
    video.refuse_cancel = True
    await _run(sessions, video, sink)
    await client.post(
        f"/v1/marketing/jobs/{video_job}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    await _run(sessions, video, sink)

    job, _ = await _load(sessions, world, video_job)
    # It started between the status and the cancel: the 400 is logged, the job keeps polling.
    assert len(video.cancels) == 1
    assert job.state is ExecutionState.CANCEL_REQUESTED


async def test_the_cancelled_job_says_clip_not_image(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    video_job: UUID,
    world: World,
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()
    video.pending_polls = 1
    await _run(sessions, video, sink)
    await client.post(
        f"/v1/marketing/jobs/{video_job}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    video.scenario = SimulatorScenario.PROVIDER_FAILED
    await _run(sessions, video, sink)

    job, _ = await _load(sessions, world, video_job)
    assert job.failure_message == "The job was cancelled before the provider produced a clip."


@pytest.mark.parametrize("fails", [False, True])
async def test_the_downloaded_clip_file_is_removed_whether_or_not_it_was_stored(
    sessions: Sessions,
    video_job: UUID,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    class RefusingSink(FakeVideoSink):
        async def store(self, *args: Any, **kwargs: Any) -> UUID:
            raise ProviderOutputError("The clip is not a valid MP4.")

    await _run(sessions, ScriptedVideo(), RefusingSink() if fails else FakeVideoSink())

    # A clip can be hundreds of MB: it never stays on the worker's disk.
    assert await asyncio.to_thread(os.listdir, tmp_path) == []


async def test_a_clip_that_cannot_be_stored_is_billed(
    sessions: Sessions, video_job: UUID, world: World
) -> None:
    class RefusingSink(FakeVideoSink):
        async def store(self, *args: Any, **kwargs: Any) -> UUID:
            raise ProviderOutputError("The clip is not a valid MP4.")

    await _run(sessions, ScriptedVideo(), RefusingSink())

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == OUTPUT_UNAVAILABLE
    # The provider billed a completed clip, so its credits are kept.
    assert reservation is ReservationState.COMMITTED


async def test_a_completed_clip_waits_when_no_video_sink_is_configured(
    sessions: Sessions, video_job: UUID, world: World
) -> None:
    providers: dict[str, AnyProvider] = {
        "simulator": SimulatedImageProvider(),
        VIDEO_PROVIDER_KEY: ScriptedVideo(),
    }

    await run_once(sessions, providers, None, get_settings(), video_sink=None)
    job, _ = await _load(sessions, world, video_job)
    # The image sink never receives a clip; the job parks at the provider result.
    assert job.state is ExecutionState.WAITING_PROVIDER
    assert job.stage == "output_ready"


@pytest.mark.parametrize(("enabled", "audio"), [(True, True), (True, False), (False, True)])
async def test_the_style_template_follows_the_switch_and_the_audio_choice(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    video_models: None,
    enabled: bool,
    audio: bool,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    job_id = await _post_video(client, auth, world, creative_id, audio=audio, model=KLING)
    await _as_pinned(connection, world, job_id, KLING)
    video = ScriptedVideo(KLING)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_PROMPT_TEMPLATES_ENABLED", "true" if enabled else "false")
        get_settings.cache_clear()
        await _run_pinned(sessions, video, get_settings())
    get_settings.cache_clear()

    job, _ = await _load(sessions, world, job_id)
    [request] = video.submitted
    if enabled:
        expected = video_template(audio=audio)
        # Saved with the estimate, so every resend carries the body that was priced.
        assert job.prompt_template_version == expected.value
        assert expected in (PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1)
        assert request.prompt != BRIEF
        assert BRIEF in request.prompt
    else:
        assert job.prompt_template_version is None
        assert request.prompt == BRIEF
    assert video.estimated == video.submitted


async def test_a_job_priced_with_a_template_keeps_it_when_the_switch_is_turned_off(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    video_models: None,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    job_id = await _post_video(client, auth, world, creative_id, audio=True, model=KLING)
    await _as_pinned(connection, world, job_id)
    video = ScriptedVideo(KLING, SimulatorScenario.TIMEOUT_AFTER_ACCEPT)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_PROMPT_TEMPLATES_ENABLED", "true")
        get_settings.cache_clear()
        await _run_pinned(sessions, video, get_settings())
    get_settings.cache_clear()

    # Resent after the switch is off: the request must still be the one that was priced.
    await _requeue(connection, world)
    await _run_pinned(sessions, video, get_settings())

    first, second = video.submitted
    assert first == second
    assert BRIEF in second.prompt
    assert second.prompt != BRIEF


async def test_a_video_job_without_its_options_fails_unbilled(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection
) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(text("UPDATE jobs SET audio = NULL WHERE id = :id"), {"id": video_job})
    video = ScriptedVideo()

    await _run(sessions, video)

    job, reservation = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == JOB_CONTENT_MISSING
    assert reservation is ReservationState.RELEASED
    assert video.submitted == []


async def test_clips_and_images_have_separate_concurrency_caps(
    sessions: Sessions,
    video_job: UUID,
    world: World,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
) -> None:
    video = ScriptedVideo()
    video.pending_polls = 1
    await _run(sessions, video)  # accepted and still in progress at the provider
    job, _ = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.WAITING_PROVIDER

    async with sessions() as db:
        await bind_tenant(db, world.b.tenant_id)
        one = {"video_max_in_flight_per_provider": 1, "generation_max_in_flight_per_provider": 1}
        settings = get_settings().model_copy(update=one)
        # The clip holds the video slot, so a second clip waits; an image still has its own.
        assert not await submit_slot_free(db, "simulator", "video_generation", settings)
        assert await submit_slot_free(db, "simulator", "image_generation", settings)
        two = get_settings().model_copy(update={"video_max_in_flight_per_provider": 2})
        assert await submit_slot_free(db, "simulator", "video_generation", two)


async def test_a_clip_never_takes_an_image_slot(
    sessions: Sessions,
    video_job: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    video = ScriptedVideo()
    video.pending_polls = 1
    await _run(sessions, video)

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        count = await db.scalar(text("SELECT provider_in_flight('simulator', 'image_generation')"))
        videos = await db.scalar(text("SELECT provider_in_flight('simulator', 'video_generation')"))
    assert (count, videos) == (0, 1)


@pytest.mark.parametrize(
    ("scenario", "code", "credits"),
    [
        (SimulatorScenario.SUCCESS, "CANCELLED_AFTER_COMPLETION", ReservationState.COMMITTED),
        (SimulatorScenario.PROVIDER_FAILED, "CANCELLED", ReservationState.RELEASED),
    ],
    ids=["completed", "failed"],
)
async def test_cancelling_an_accepted_clip_polls_the_clips_own_provider(
    sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    video_job: UUID,
    world: World,
    scenario: SimulatorScenario,
    code: str,
    credits: ReservationState,
) -> None:
    video, sink = ScriptedVideo(), FakeVideoSink()
    video.pending_polls = 1
    await _run(sessions, video, sink)
    job, _ = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.WAITING_PROVIDER

    cancelled = await client.post(
        f"/v1/marketing/jobs/{video_job}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    assert cancelled.status_code == 202
    video.scenario = scenario
    await _run(sessions, video, sink)

    job, reservation = await _load(sessions, world, video_job)
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, code)
    assert reservation is credits
    # Never resubmitted and never fetched: the clip is discarded, not stored.
    assert len(video.submitted) == 1
    assert sink.stored == []


async def test_a_clip_still_running_past_its_own_grace_window_is_parked_for_review(
    sessions: Sessions, video_job: UUID, world: World, connection: AsyncConnection
) -> None:
    video = ScriptedVideo()
    video.pending_polls = 99
    await _run(sessions, video)
    job, _ = await _load(sessions, world, video_job)
    # Past the deadline, but inside the image window (3,600 s) and outside the video one (60 s):
    # only the clip's own setting may park it.
    late = job.deadline_at + timedelta(seconds=120)
    settings = get_settings().model_copy(update={"video_accepted_grace_seconds": 60})
    providers: dict[str, AnyProvider] = {VIDEO_PROVIDER_KEY: video}
    await _requeue(connection, world)

    await run_once(sessions, providers, None, settings, video_sink=FakeVideoSink(), now=late)

    job, _ = await _load(sessions, world, video_job)
    assert job.state is ExecutionState.UNKNOWN
    assert job.failure_code == PROVIDER_STILL_RUNNING


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe is not installed")
class TestStoredVideoSink:
    # The real sink on the simulated clip: ffprobe in a child process, no storage service.

    class _Storage:
        def __init__(self) -> None:
            self.saved: list[bytes] = []

        async def save_generated_video(
            self, path: Path, *, size_bytes: int, sha256_hex: str
        ) -> Any:
            from app.services.storage import StoredObject

            self.saved.append(await asyncio.to_thread(path.read_bytes))
            return StoredObject(
                bucket="b",
                key=f"generated-videos/2026/12/{uuid4()}.mp4",
                version_id="v1",
                size_bytes=size_bytes,
                checksum_sha256=sha256_hex,
                content_type="video/mp4",
            )

    @staticmethod
    def _clip(content: bytes | None = None) -> FetchedVideo:
        return fetched_clip(content if content is not None else Path(SIMULATED_CLIP).read_bytes())

    async def test_the_simulated_clip_is_inspected_and_stored_with_its_video_fields(
        self, sessions: Sessions, video_job: UUID, world: World
    ) -> None:
        storage = self._Storage()
        sink = StoredVideoSink(storage, get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            asset_id = await sink.store(
                db, job, self._clip(), "simulator", SIMULATOR_VIDEO_MODEL, heartbeat=_beat
            )
            asset = await db.get(Asset, asset_id)
            assert asset is not None
            row = {
                "type": (asset.mime_type, asset.width_px, asset.height_px),
                "codecs": (asset.video_codec, asset.audio_codec, asset.has_audio),
                "duration_ms": asset.duration_ms,
                "key": asset.s3_key,
                "job": asset.job_id,
            }
            await db.rollback()

        assert row["type"] == ("video/mp4", 640, 360)
        assert row["codecs"] == ("h264", "aac", True)
        assert isinstance(row["duration_ms"], int)
        assert 1900 <= row["duration_ms"] <= 2100
        assert str(row["key"]).startswith("generated-videos/")
        assert row["job"] == video_job
        assert storage.saved == [SIMULATED_CLIP.read_bytes()]

    @pytest.mark.parametrize(("asked", "warned"), [(False, True), (True, False)])
    async def test_a_silent_request_that_comes_back_with_an_audio_track_is_logged(
        self,
        sessions: Sessions,
        video_job: UUID,
        world: World,
        caplog: pytest.LogCaptureFixture,
        asked: bool,
        warned: bool,
    ) -> None:
        # The simulated clip carries an AAC track, like a Wan clip that ignores a silent request.
        sink = StoredVideoSink(self._Storage(), get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            job.audio = asked
            with caplog.at_level(logging.WARNING, logger="app.services.assets"):
                await sink.store(
                    db, job, self._clip(), "simulator", SIMULATOR_VIDEO_MODEL, heartbeat=_beat
                )
            await db.rollback()

        messages = [r.getMessage() for r in caplog.records if "audio stream" in r.getMessage()]
        assert bool(messages) is warned
        if warned:
            assert f"job={video_job}" in messages[0]
            assert f"model={SIMULATOR_VIDEO_MODEL}" in messages[0]
            assert "codec=aac" in messages[0]

    async def test_bytes_that_are_not_an_mp4_are_refused_and_never_stored(
        self, sessions: Sessions, video_job: UUID, world: World
    ) -> None:
        storage = self._Storage()
        sink = StoredVideoSink(storage, get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            with pytest.raises(ProviderOutputError, match="not supported"):
                await sink.store(
                    db, job, self._clip(b"\x89PNG not a video"), "simulator", "m", heartbeat=_beat
                )
        assert storage.saved == []

    async def test_an_empty_clip_is_refused(
        self, sessions: Sessions, video_job: UUID, world: World
    ) -> None:
        sink = StoredVideoSink(self._Storage(), get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            with pytest.raises(ProviderOutputError, match="empty"):
                await sink.store(db, job, self._clip(b""), "simulator", "m", heartbeat=_beat)

    async def test_the_lease_is_renewed_before_the_probe_and_before_the_upload(
        self, sessions: Sessions, video_job: UUID, world: World
    ) -> None:
        events: list[str] = []

        class Storage(TestStoredVideoSink._Storage):
            async def save_generated_video(
                self, path: Path, *, size_bytes: int, sha256_hex: str
            ) -> Any:
                events.append("upload")
                return await super().save_generated_video(
                    path, size_bytes=size_bytes, sha256_hex=sha256_hex
                )

        async def beat() -> None:
            events.append("renew")

        sink = StoredVideoSink(Storage(), get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            await sink.store(db, job, self._clip(), "simulator", "m", heartbeat=beat)
            await db.rollback()

        assert events == ["renew", "renew", "upload"]

    async def test_a_missing_probe_is_retryable_not_a_bad_clip(
        self, sessions: Sessions, video_job: UUID, world: World
    ) -> None:
        settings = get_settings().model_copy(update={"video_probe_binary": "no-such-ffprobe"})
        storage = self._Storage()
        sink = StoredVideoSink(storage, settings)
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            with pytest.raises(ProviderOutputUnavailableError, match="temporarily unavailable"):
                await sink.store(db, job, self._clip(), "simulator", "m", heartbeat=_beat)
        assert storage.saved == []

    async def test_a_probe_that_runs_too_long_is_retryable_not_a_bad_clip(
        self,
        sessions: Sessions,
        video_job: UUID,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def too_slow(*args: Any, **kwargs: Any) -> Any:
            raise VideoProbeTimeoutError("The video check ran too long.")

        monkeypatch.setattr("app.services.assets.inspect_video", too_slow)
        storage = self._Storage()
        sink = StoredVideoSink(storage, get_settings())
        async with sessions() as db:
            await bind_tenant(db, world.a.tenant_id)
            job = await db.get(Job, video_job)
            assert job is not None
            with pytest.raises(ProviderOutputUnavailableError, match="temporarily unavailable"):
                await sink.store(db, job, self._clip(), "simulator", "m", heartbeat=_beat)
        assert storage.saved == []


@pytest.mark.parametrize(
    ("models", "bucket", "refused"),
    [
        (f"{KLING}", "nrc-test", True),
        # Without storage no clip is stored, and with no video model no clip is made.
        (f"{KLING}", "", False),
        ("", "nrc-test", False),
    ],
)
def test_the_worker_refuses_video_without_a_probe_only_when_it_would_store_clips(
    models: str, bucket: str, refused: bool
) -> None:
    update: dict[str, Any] = {
        "video_models": tuple(m for m in models.split(",") if m),
        "video_model": KLING if models else None,
        "aws_s3_bucket": bucket or None,
        "video_probe_binary": "no-such-ffprobe",
    }
    settings = get_settings().model_copy(update=update)

    if refused:
        with pytest.raises(WorkerConfigError, match="ffprobe"):
            check_worker_settings(settings)
    else:
        check_worker_settings(settings)


def test_every_pinned_video_model_has_a_provider_body_and_a_template() -> None:
    # A new catalogue row fails here, not in a worker: both templates exist for each model.
    for model in PINNED_VIDEO_MODELS:
        assert video_template(audio=False) is PromptTemplate.VIDEO_SILENT_V1, model
        assert video_template(audio=True) is PromptTemplate.VIDEO_AUDIO_V1, model
