# The scripted NRC-9 video pipeline shared by the video validation tests: frame sampler, OCR,
# transcriber, video model and storage are fakes, so nothing touches the network or needs
# ffmpeg. Test modules import these from here, never from each other.

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings
from app.models import Job
from app.services import video_validation_jobs
from app.services.providers.base import ProviderError
from app.services.providers.ocr import OcrResult, OcrWord
from app.services.providers.video import (
    BeforeCall,
    CostKind,
    JudgePrompt,
    TimedWord,
    Transcript,
    VideoJudgeReply,
    VideoLocation,
)
from app.services.storage import DownloadedObject, StorageError
from app.services.video_frames import SampledFrame, Sampling
from app.workers.connector import VideoValidationHandler
from tests.conftest import SeededTenant, owner_sql

BUCKET = "synthetic-bucket"
OWNER = "123456789012"
DISCLOSURE = "This is a research study. Taking part is voluntary."
ELIGIBILITY = "Adults aged 18 to 75 with high blood pressure may be able to join."
CLEAN_SCREEN = (ELIGIBILITY, DISCLOSURE)
DURATION_MS = 4000


def jpeg(dark: int, light: int) -> bytes:
    # Vertical stripes: any box inside has a dark and a light side, so the measured contrast is
    # the one between the two greys.
    picture = Image.new("L", (200, 200), light)
    for x in range(0, 200, 8):
        for y in range(200):
            for dx in range(4):
                picture.putpixel((x + dx, y), dark)
    out = BytesIO()
    picture.save(out, format="JPEG", quality=95)
    return out.getvalue()


STRIPES = jpeg(0, 255)
FAINT = jpeg(110, 140)


def ocr_of(
    *lines: str,
    confidence: float | None = 99.0,
    simulated: bool = False,
    low: frozenset[str] = frozenset(),
) -> OcrResult:
    # Every word of line i gets a box on row i. A line named in `low` is read at 40% confidence.
    rows = [
        tuple(
            OcrWord(
                word,
                (0.1 * n, 0.1 * row, 0.1 * n + 0.08, 0.1 * row + 0.05),
                40.0 if line in low else confidence,
            )
            for n, word in enumerate(line.split(), start=1)
        )
        for row, line in enumerate(lines)
    ]
    return OcrResult(lines=tuple(rows), engine_version="test-ocr", is_simulated=simulated)


def make_transcript(
    text_: str = "Talk with a nurse today.",
    *,
    languages: frozenset[str] = frozenset({"en"}),
    start_ms: int = 0,
    step_ms: int = 400,
    confidence: float | None = 0.99,
) -> Transcript:
    words = tuple(
        TimedWord(word, start_ms + i * step_ms, start_ms + i * step_ms + 300)
        for i, word in enumerate(text_.split())
    )
    # Sure of every word by default, so the language floor is met and no language check runs.
    return Transcript(
        text_, languages, words, "test-transcribe", 0, word_confidences=(confidence,) * len(words)
    )


Lines = Callable[[int], "tuple[str, ...] | ProviderError"]


class ScriptedOcr:
    """OCR over frames made by FakeFrames: each frame's jpeg ends with |<ms>."""

    engine_version = "test-ocr"
    is_simulated = False

    def __init__(self, lines: Lines | None = None, confidence: float | None = 99.0) -> None:
        self.lines = lines or (lambda ms: CLEAN_SCREEN)
        self.confidence = confidence
        # Lines read at low confidence whatever `confidence` says.
        self.low: frozenset[str] = frozenset()
        self.calls: list[int] = []
        self.guard: Guard | None = None
        self.during: Callable[[], None] | None = None

    async def read(self, image: bytes) -> OcrResult:
        ms = int(image.rsplit(b"|", 1)[1])
        self.calls.append(ms)
        if self.guard is not None:
            self.guard.note("ocr")
        if self.during is not None:
            self.during()
        outcome = self.lines(ms)
        if isinstance(outcome, ProviderError):
            raise outcome
        return ocr_of(*outcome, confidence=self.confidence, low=self.low)


class ScriptedTranscriber:
    engine_version = "test-transcribe"
    is_simulated = False

    def __init__(self, transcript: Transcript | None = None) -> None:
        self.transcript = transcript or make_transcript()
        # Raised one per call, in order, before a call answers.
        self.errors: list[Exception] = []
        self.calls = 0
        self.jobs: set[str] = set()
        self.polls = 0
        self.waiting = False
        self.finished = False
        self.guard: Guard | None = None
        self.during: Callable[[], None] | None = None
        # The language check (a second job with no language restriction).
        self.identified: frozenset[str] | None = None
        self.language_errors: list[Exception] = []
        self.language_calls = 0
        self.language_jobs: set[str] = set()

    async def transcribe(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> Transcript:
        self.calls += 1
        self.jobs.add(job_token)
        if self.guard is not None:
            self.guard.note("transcribe")
        if on_wait is not None:
            self.polls += 1
            self.waiting = True
            await on_wait()
            self.waiting = False
        if self.during is not None:
            self.during()
        if self.errors:
            raise self.errors.pop(0)
        self.finished = True
        return self.transcript

    async def identify_languages(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> frozenset[str]:
        self.language_calls += 1
        self.language_jobs.add(job_token)
        if on_wait is not None:
            await on_wait()
        if self.language_errors:
            raise self.language_errors.pop(0)
        # By default the service names what the transcript already says it heard.
        return self.identified if self.identified is not None else self.transcript.languages


@dataclass
class ScriptedJudge:
    """A non-simulated video model that answers every rule PASS except the rules in `fail`."""

    model_id: str = "video-model-a"
    fail: dict[str, dict[str, Any]] = field(default_factory=dict)
    raw: str | None = None
    # Entries of the answer's "not_assessed" list (kind, optional start_ms and end_ms).
    not_assessed: list[dict[str, Any]] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)
    prompts: list[JudgePrompt] = field(default_factory=list)
    locations: list[VideoLocation] = field(default_factory=list)
    durations: list[int] = field(default_factory=list)
    is_simulated: bool = False
    guard: Guard | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    hold: asyncio.Event | None = None
    # What the model would cost for one video, whatever its length (the cost cap tests).
    price_usd: Decimal = Decimal("0.025")

    def estimate_cost_usd(self, *, duration_ms: int, max_output_tokens: int) -> Decimal:
        return self.price_usd

    async def judge(
        self, video: VideoLocation, prompt: JudgePrompt, *, duration_ms: int
    ) -> VideoJudgeReply:
        self.prompts.append(prompt)
        self.locations.append(video)
        self.durations.append(duration_ms)
        if self.guard is not None:
            self.guard.note("judge")
        self.started.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.errors:
            raise self.errors.pop(0)
        results = []
        for rule_id in prompt.rule_ids:
            item: dict[str, Any] = {
                "rule_id": rule_id,
                "result": "PASS",
                "explanation": "ok",
                "evidence_node_keys": [],
            }
            if rule_id in self.fail:
                item |= {"result": "FAIL", "explanation": "breaks the rule", **self.fail[rule_id]}
            results.append(item)
        return VideoJudgeReply(
            raw=self.raw
            if self.raw is not None
            else json.dumps({"results": results, "not_assessed": self.not_assessed}),
            stop_reason="end_turn",
            model_id=self.model_id,
            attempts=1,
            latency_ms=0,
            cost_usd=Decimal("0.0123"),
            cost_kind=CostKind.ESTIMATED,
            estimated_output_tokens=10,
            is_simulated=self.is_simulated,
        )


class Guard:
    """Records whether the job's session had a transaction open at each outside call."""

    def __init__(self) -> None:
        self.db: AsyncSession | None = None
        self.seen: list[tuple[str, bool]] = []

    def note(self, name: str) -> None:
        # Only a job run through GuardedHandler hands over its session.
        if self.db is not None:
            self.seen.append((name, self.db.in_transaction()))


class FakeStorage:
    def __init__(self) -> None:
        self.bucket = BUCKET
        self.objects: dict[str, bytes] = {}
        self.error = False
        self.downloads: list[tuple[str, str | None]] = []
        self.paths: list[Path] = []
        self.guard: Guard | None = None
        self.delay = 0.0
        self.hold: asyncio.Event | None = None
        self.cancelled = False

    async def download_to(
        self,
        path: Path,
        key: str,
        *,
        version_id: str | None,
        max_bytes: int,
        timeout_seconds: float,
    ) -> DownloadedObject:
        self.downloads.append((key, version_id))
        self.paths.append(path)
        if self.guard is not None:
            self.guard.note("download")
        if self.error or key not in self.objects:
            raise StorageError
        try:
            if self.hold is not None:
                await self.hold.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        data = self.objects[key]
        await asyncio.to_thread(path.write_bytes, data)
        return DownloadedObject(len(data), hashlib.sha256(data).hexdigest())


class FakeFrames:
    """Stands in for sample_frames (ffmpeg): one frame per interval from 0 to the clip's end."""

    def __init__(self) -> None:
        self.calls = 0
        self.paths: list[Path] = []
        self.error: Exception | None = None
        self.empty = False
        self.jpeg = STRIPES

    async def __call__(self, path: Path, *, duration_ms: int, settings: Settings) -> Sampling:
        self.calls += 1
        self.paths.append(path)
        assert await asyncio.to_thread(path.exists), "the video is downloaded before frames"
        if self.error is not None:
            raise self.error
        interval = settings.video_keyframe_interval_ms
        if self.empty:
            return Sampling(frames=(), covered_ms=0, skipped_count=0)
        inside = duration_ms // interval + 1
        count = min(inside, settings.video_keyframe_max_count)
        frames = tuple(
            SampledFrame(ms=i * interval, jpeg=self.jpeg + b"|" + str(i * interval).encode())
            for i in range(count)
        )
        return Sampling(frames, min(duration_ms, count * interval), inside - count)


class GuardedHandler(VideoValidationHandler):
    # Hands the job's session to the guard, so the fakes can see whether a transaction is open.
    def __init__(self, guard: Guard, **injected: Any) -> None:
        super().__init__(**injected)
        self._guard = guard

    async def handle(self, db: AsyncSession, job: Job, step: Any) -> float | None:
        self._guard.db = db
        return await super().handle(db, job, step)


class FakeAudioCheck:
    """Stands in for check_audio_decodes (ffmpeg): the sound decodes unless `error` is set."""

    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    async def __call__(self, path: Path, settings: Settings) -> None:
        self.calls += 1
        assert await asyncio.to_thread(path.exists), "the video is downloaded before the check"
        if self.error is not None:
            raise self.error


@dataclass
class Rig:
    ocr: ScriptedOcr
    transcriber: ScriptedTranscriber
    judge: ScriptedJudge
    storage: FakeStorage
    frames: FakeFrames
    guard: Guard
    audio: FakeAudioCheck = field(default_factory=FakeAudioCheck)

    def handler(self) -> GuardedHandler:
        return GuardedHandler(
            self.guard,
            ocr=self.ocr,
            transcriber=self.transcriber,
            video_judge=self.judge,
            storage=self.storage,
            bucket_owner=OWNER,
        )


def make_rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    # Every part scripted, the frame sampler and the audio check (ffmpeg) replaced.
    made = Rig(
        ScriptedOcr(),
        ScriptedTranscriber(),
        ScriptedJudge(),
        FakeStorage(),
        FakeFrames(),
        Guard(),
    )
    for part in (made.ocr, made.transcriber, made.judge, made.storage):
        part.guard = made.guard
    monkeypatch.setattr(video_validation_jobs, "sample_frames", made.frames)
    monkeypatch.setattr(video_validation_jobs, "check_audio_decodes", made.audio)
    return made


async def stored_video(
    connection: AsyncConnection,
    tenant: SeededTenant,
    data: bytes,
    *,
    version: str | None = "v1",
    duration_ms: int = DURATION_MS,
    audio_codec: str | None = "aac",
    person: str = "no",
    auth_ref: str | None = None,
    size_bytes: int | None = None,
) -> str:
    # An uploaded video that passed inspection and its asset row, as the media worker leaves them.
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": tenant.study_id,
        "checksum": hashlib.sha256(data).hexdigest(),
        "key": f"uploads/2026/12/{asset_id}.mp4",
        "version": version,
        "duration": duration_ms,
        "acodec": audio_codec,
        "has_audio": audio_codec is not None,
        "size": len(data) if size_bytes is None else size_bytes,
        "person": person,
        "ref": auth_ref,
    }
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " upload_url_expires_at, identifiable_person, usage_authorization_ref, created_by)"
        " VALUES (:id, :tenant, :study, 'creative_media', 'READY', '[SYNTHETIC] clip.mp4',"
        " 'video/mp4', :size, :checksum, 'synthetic-bucket', :key, now(), :person, :ref,"
        " 'creator-a')",
        params,
    )
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, name, bucket, s3_key,"
        " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version)"
        " VALUES (:id, :tenant, 'uploaded', :id, :study, '[SYNTHETIC] clip.mp4',"
        " 'synthetic-bucket', :key, :version, 'video/mp4', 1080, 1920, :size, :checksum,"
        " 'creator-a', :duration, 30, 'mp4', 'h264', :acodec, :has_audio, 'ffprobe', 'synthetic')",
        params,
    )
    return str(asset_id)
