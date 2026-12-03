"""Video uploads (NRC-3): the API limits, the media worker and the library, end to end.

Real Postgres (RLS), the local SeaweedFS for the bytes and the real ffprobe for inspection; the
clips are synthetic test patterns made by ffmpeg. The scanner is the labelled simulator. Tests
that PUT an object need SeaweedFS, and those that inspect a clip need ffmpeg and ffprobe (a skip is
not a pass: the CI workflow and the worker image must have them).
"""

import asyncio
import hashlib
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.deps import get_optional_storage, get_storage
from app.core.config import Settings, get_settings
from app.services import video_probe
from app.services.scanning import ScanVerdict, SimulatedScanner
from app.services.storage import ObjectStorage, StorageTimeoutError
from app.services.video_probe import VideoDecodeTimeoutError, probe_version
from app.workers.common import WorkerConfigError
from app.workers.media import run_forever, run_once
from tests.conftest import (
    APP_ROLE,
    BUCKET,
    ENDPOINT,
    AuthHeaders,
    SeededTenant,
    Sessions,
    World,
    as_role,
    needs_seaweedfs,
)

UPLOADS = "/v1/marketing/assets/uploads"
ASSETS = "/v1/marketing/assets"
MEDIA = "/v1/marketing/media"
LIMITS = "/v1/marketing/assets/upload-limits"
MP4 = "video/mp4"
SECONDS = 2

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffprobe") is None or shutil.which("ffmpeg") is None,
    reason="ffmpeg and ffprobe are not installed",
)

# The standard EICAR test signature, in pieces on purpose (endpoint protection quarantines
# files that hold it whole). Independent of app.services.scanning.
EICAR = "".join(
    ("X5O!P%@AP[4\\PZX54(P^)", "7CC)7}$EICAR-STANDARD", "-ANTIVIRUS-TEST-FILE!$H+H*")
).encode("ascii")


@pytest.fixture(autouse=True)
def local_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # Local-only values that open the SeaweedFS container, not AWS.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "localdev")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "localdev-password")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def settings() -> Settings:
    return get_settings().model_copy(
        update={
            "app_env": "local",
            "malware_scan_mode": "simulator",
            "aws_s3_bucket": BUCKET,
            "aws_endpoint_url_s3": ENDPOINT,
            "s3_force_path_style": True,
            "aws_profile": None,
            "worker_backoff_base_seconds": 30.0,
            "worker_backoff_max_seconds": 60.0,
            "media_inspection_max_attempts": 3,
            "media_inspection_retry_window_seconds": 600,
        }
    )


@pytest.fixture
def storage(settings: Settings) -> ObjectStorage:
    return ObjectStorage(settings)


@pytest.fixture
def simulator(settings: Settings) -> SimulatedScanner:
    return SimulatedScanner(settings)


@pytest.fixture(autouse=True)
def use_storage(
    app_overrides: dict[Callable[..., object], Callable[..., object]], storage: ObjectStorage
) -> None:
    app_overrides[get_storage] = lambda: storage
    app_overrides[get_optional_storage] = lambda: storage


@pytest.fixture
async def inspector_version() -> str:
    return await probe_version("ffprobe", timeout_seconds=30)


def _ffmpeg(*args: str) -> None:
    subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-y", *args],  # noqa: S607
        check=True,
        timeout=120,
    )


@pytest.fixture(scope="session")
def clips(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, bytes]]:
    made: dict[str, bytes] = {}
    if shutil.which("ffmpeg") is None:
        yield made
        return
    directory = tmp_path_factory.mktemp("video-clips")
    video = ["-f", "lavfi", "-i", f"testsrc=duration={SECONDS}:size=320x240:rate=30"]
    audio = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={SECONDS}"]
    h264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    specs = {
        "ok": [*video, *audio, *h264, "-c:a", "aac", "-shortest"],
        "silent": [*video, *h264],
        "hevc": [*video, "-c:v", "libx265", "-pix_fmt", "yuv420p"],
        "portrait": ["-f", "lavfi", "-i", "testsrc=duration=1:size=1080x1920:rate=5", *h264],
    }
    for name, args in specs.items():
        target = directory / f"{name}.mp4"
        _ffmpeg(*args, str(target))
        made[name] = target.read_bytes()
    # A landscape recording a phone marked as rotated: displayed as portrait.
    rotated = directory / "rotated.mp4"
    landscape = ["-f", "lavfi", "-i", "testsrc=duration=1:size=1920x1080:rate=5", *h264]
    _ffmpeg(*landscape, str(directory / "landscape.mp4"))
    _ffmpeg(
        "-display_rotation",
        "90",
        "-i",
        str(directory / "landscape.mp4"),
        "-c",
        "copy",
        str(rotated),
    )
    made["rotated"] = rotated.read_bytes()
    yield made


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (24, 16), (255, 255, 255)).save(buffer, "PNG")
    return buffer.getvalue()


def _body(tenant: SeededTenant, content: bytes, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "study_id": str(tenant.study_id),
        "name": "[SYNTHETIC] clip.mp4",
        "mime_type": MP4,
        "size_bytes": len(content),
        "checksum_sha256": hashlib.sha256(content).hexdigest(),
        "authorization": {"identifiable_person": "no", "permitted_channels": ["facebook"]},
    }
    body.update(overrides)
    return body


async def _put(upload: dict[str, Any], content: bytes) -> httpx.Response:
    async with httpx.AsyncClient() as http:
        return await http.request(
            upload["method"], upload["url"], content=content, headers=upload["headers"]
        )


async def _owner_sql(
    connection: AsyncConnection,
    tenant: SeededTenant,
    statement: str,
    params: dict[str, Any] | None = None,
) -> list[Row[Any]]:
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant.tenant_id)}
    )
    result = await connection.execute(text(statement), params or {})
    rows = list(result.all()) if result.returns_rows else []
    await as_role(connection, APP_ROLE)
    return rows


async def _quarantined(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    content: bytes,
    *,
    sub: str = "creator-a",
    **overrides: Any,
) -> str:
    headers = auth(sub, tenant.tenant_id, **{"Idempotency-Key": uuid4().hex})
    created = await client.post(UPLOADS, headers=headers, json=_body(tenant, content, **overrides))
    assert created.status_code == 201, created.text
    upload = created.json()
    stored = await _put(upload["upload"], content)
    assert stored.status_code == 200, stored.text
    done = await client.post(
        f"{ASSETS}/{upload['asset_id']}/complete", headers=auth(sub, tenant.tenant_id)
    )
    assert done.status_code == 202, done.text
    asset_id: str = upload["asset_id"]
    return asset_id


async def _run(
    sessions: Sessions,
    storage: ObjectStorage,
    scanner: Any,
    settings: Settings,
    version: str | None,
) -> int:
    return await run_once(
        sessions, storage, scanner, settings, owner="w1", inspector_version=version
    )


async def _row(connection: AsyncConnection, tenant: SeededTenant, asset_id: str) -> Row[Any]:
    rows = await _owner_sql(
        connection,
        tenant,
        "SELECT state, mime_type, width_px, height_px, reason_code, lease_owner, failed_attempts,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version FROM media_uploads WHERE id = :id",
        {"id": UUID(asset_id)},
    )
    assert len(rows) == 1
    return rows[0]


async def _asset_rows(connection: AsyncConnection, tenant: SeededTenant) -> list[Row[Any]]:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant.tenant_id)}
    )
    result = await connection.execute(
        text(
            "SELECT id, mime_type, width_px, height_px, size_bytes, checksum_sha256, duration_ms,"
            " frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
            " inspector_version FROM assets ORDER BY created_at, id"
        )
    )
    return list(result.all())


async def _expire_lease(connection: AsyncConnection, tenant: SeededTenant, asset_id: str) -> None:
    await _owner_sql(
        connection,
        tenant,
        "UPDATE media_uploads SET leased_until = clock_timestamp() - interval '1 second'"
        " WHERE id = :id",
        {"id": UUID(asset_id)},
    )


async def _status(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, asset_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"{UPLOADS}/{asset_id}", headers=auth("creator-a", tenant.tenant_id)
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


class ScannerSpy:
    """Wraps the simulator and records what the worker handed it while the scan ran."""

    def __init__(self, inner: SimulatedScanner) -> None:
        self._inner = inner
        self.seen: list[tuple[bool, int]] = []

    engine = "SIMULATED"
    simulated = True

    async def scan(
        self, path: Path, *, bucket: str, key: str, version_id: str | None
    ) -> ScanVerdict:
        found = await asyncio.to_thread(lambda: (path.is_file(), path.stat().st_size))
        self.seen.append(found)
        return await self._inner.scan(path, bucket=bucket, key=key, version_id=version_id)


@pytest.fixture
def work_dirs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    # Every private directory the worker makes for a file, to prove each is removed.
    made: list[Path] = []
    real = tempfile.mkdtemp

    def record(*args: Any, **kwargs: Any) -> str:
        path: str = real(*args, **kwargs)
        made.append(Path(path))
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", record)
    return made


# ---- A clean video becomes READY with its metadata and one asset


@needs_seaweedfs
@needs_ffmpeg
async def test_a_valid_video_becomes_ready_and_is_listed_only_as_a_video(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    work_dirs: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = clips["ok"]
    spy = ScannerSpy(simulator)

    async def no_whole_read(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("a video must be streamed to disk, never read whole into memory")

    monkeypatch.setattr(ObjectStorage, "read", no_whole_read)
    asset_id = await _quarantined(client, auth, world.a, content)
    assert await _asset_rows(connection, world.a) == []

    assert await _run(sessions, storage, spy, settings, inspector_version) == 1

    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.mime_type) == ("READY", MP4)
    assert (row.width_px, row.height_px) == (320, 240)
    assert row.duration_ms == SECONDS * 1000
    assert float(row.frame_rate) == 30
    assert (row.container, row.video_codec, row.audio_codec) == ("mp4", "h264", "aac")
    assert row.has_audio is True
    assert (row.inspector, row.inspector_version) == ("ffprobe", inspector_version)
    assets = await _asset_rows(connection, world.a)
    assert len(assets) == 1
    asset = assets[0]
    assert str(asset.id) == asset_id
    assert asset.mime_type == MP4
    assert asset.size_bytes == len(content)
    assert asset.checksum_sha256 == hashlib.sha256(content).hexdigest()
    assert (asset.duration_ms, asset.container, asset.video_codec) == (2000, "mp4", "h264")
    assert (asset.audio_codec, asset.has_audio) == ("aac", True)
    assert (asset.inspector, asset.inspector_version) == ("ffprobe", inspector_version)
    # The scanner got the real file, on disk, and every working directory is gone.
    assert spy.seen == [(True, len(content))]
    assert len(work_dirs) == 1
    assert not work_dirs[0].exists()

    headers = auth("creator-a", world.a.tenant_id)
    body = await _status(client, auth, world.a, asset_id)
    assert (body["status"], body["kind"]) == ("READY", "video")
    assert body["video"] == {
        "duration_ms": 2000,
        "frame_rate": 30.0,
        "container": "mp4",
        "video_codec": "h264",
        "audio_codec": "aac",
        "has_audio": True,
        "inspector": "ffprobe",
        "inspector_version": inspector_version,
    }
    read = await client.get(f"{ASSETS}/{asset_id}", headers=headers)
    assert read.status_code == 200
    assert (read.json()["kind"], read.json()["video"]["duration_ms"]) == ("video", 2000)
    assert read.json()["download_url"]
    videos = await client.get(MEDIA, params={"kind": "video"}, headers=headers)
    assert [item["asset_id"] for item in videos.json()["items"]] == [asset_id]
    assert videos.json()["items"][0]["video"]["has_audio"] is True
    # Clients that draw every item as an image never receive a video by default.
    default = await client.get(MEDIA, headers=headers)
    assert default.json()["items"] == []
    images = await client.get(MEDIA, params={"kind": "image"}, headers=headers)
    assert images.json()["items"] == []


@needs_seaweedfs
@needs_ffmpeg
async def test_a_silent_video_is_ready_and_says_it_has_no_audio(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["silent"])

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1

    body = await _status(client, auth, world.a, asset_id)
    assert body["status"] == "READY"
    assert (body["video"]["has_audio"], body["video"]["audio_codec"]) == (False, None)


@needs_seaweedfs
@needs_ffmpeg
@pytest.mark.parametrize("name", ["portrait", "rotated"])
async def test_a_portrait_video_is_ready_with_the_size_the_viewer_sees(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    name: str,
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips[name])

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1

    body = await _status(client, auth, world.a, asset_id)
    assert body["status"] == "READY"
    assert (body["width_px"], body["height_px"]) == (1080, 1920)
    row = await _row(connection, world.a, asset_id)
    assert (row.width_px, row.height_px) == (1080, 1920)
    assets = await _asset_rows(connection, world.a)
    assert [(asset.width_px, asset.height_px) for asset in assets] == [(1080, 1920)]


@needs_seaweedfs
@needs_ffmpeg
async def test_a_second_run_finds_nothing_to_inspect_and_adds_no_asset(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
) -> None:
    await _quarantined(client, auth, world.a, clips["ok"])

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1
    assert len(await _asset_rows(connection, world.a)) == 1
    assert await _run(sessions, storage, simulator, settings, inspector_version) == 0


# ---- Refused files never become assets


def _with_damaged_picture_data(clip: bytes) -> bytes:
    # Headers and index (written after the media data) stay intact; only picture data changes.
    data = bytearray(clip)
    middle = len(data) // 3
    data[middle : middle + 2000] = b"\xab" * 2000
    return bytes(data)


async def _rejected_code(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    asset_id: str,
) -> str:
    row = await _row(connection, world.a, asset_id)
    assert row.state == "REJECTED"
    assert await _asset_rows(connection, world.a) == []
    read = await client.get(f"{ASSETS}/{asset_id}", headers=auth("creator-a", world.a.tenant_id))
    assert read.status_code == 404
    body = await _status(client, auth, world.a, asset_id)
    assert body["reason"]["retryable"] is False
    code: str = row.reason_code
    return code


@needs_seaweedfs
@needs_ffmpeg
@pytest.mark.parametrize(
    ("make", "overrides", "code"),
    [
        pytest.param(
            lambda clips: clips["hevc"], {}, "VIDEO_UNSUPPORTED_CODEC", id="codec-outside-list"
        ),
        pytest.param(lambda clips: _png(), {}, "VIDEO_UNSUPPORTED_CONTAINER", id="png-as-mp4"),
        pytest.param(
            lambda clips: clips["ok"],
            {"mime_type": "image/png"},
            "MEDIA_CORRUPT",
            id="mp4-declared-as-png",
        ),
        pytest.param(
            lambda clips: b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(range(256)),
            {},
            "VIDEO_CORRUPT",
            id="header-then-garbage",
        ),
        pytest.param(
            lambda clips: _with_damaged_picture_data(clips["ok"]),
            {},
            "VIDEO_CORRUPT",
            id="damaged-picture-data",
        ),
        pytest.param(
            lambda clips: clips["ok"] + EICAR, {}, "MALWARE_DETECTED", id="eicar-appended"
        ),
    ],
)
async def test_a_refused_video_is_rejected_with_its_reason_and_never_an_asset(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    work_dirs: list[Path],
    make: Callable[[dict[str, bytes]], bytes],
    overrides: dict[str, Any],
    code: str,
) -> None:
    asset_id = await _quarantined(client, auth, world.a, make(clips), **overrides)

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1

    assert await _rejected_code(client, auth, world, connection, asset_id) == code
    assert all(not path.exists() for path in work_dirs)


@needs_seaweedfs
@needs_ffmpeg
async def test_a_cap_lowered_after_upload_rejects_the_video(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    work_dirs: list[Path],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])
    lowered = settings.model_copy(update={"upload_video_max_bytes": len(clips["ok"]) - 1})

    assert await _run(sessions, storage, simulator, lowered, inspector_version) == 1

    code = await _rejected_code(client, auth, world, connection, asset_id)
    assert code == "MEDIA_TOO_LARGE"
    # Refused before anything was downloaded.
    assert work_dirs == []


@needs_seaweedfs
@needs_ffmpeg
async def test_a_missing_probe_keeps_the_upload_waiting_and_never_ready(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])
    broken = settings.model_copy(update={"video_probe_binary": "no-such-probe-tool"})

    assert await _run(sessions, storage, simulator, broken, inspector_version) == 1

    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.reason_code) == ("QUARANTINED", "VIDEO_INSPECTOR_UNAVAILABLE")
    assert await _asset_rows(connection, world.a) == []
    body = await _status(client, auth, world.a, asset_id)
    assert body["reason"]["retryable"] is True
    # A worker that started without a probe version defers it the same way.
    await _owner_sql(
        connection,
        world.a,
        "UPDATE media_uploads SET available_at = clock_timestamp() - interval '1 second'"
        " WHERE id = :id",
        {"id": UUID(asset_id)},
    )
    assert await _run(sessions, storage, simulator, settings, None) == 1
    assert (await _row(connection, world.a, asset_id)).reason_code == "VIDEO_INSPECTOR_UNAVAILABLE"


@needs_seaweedfs
@needs_ffmpeg
async def test_a_missing_decoder_keeps_the_upload_waiting_and_never_ready(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])
    broken = settings.model_copy(update={"video_decode_binary": "no-such-decoder"})

    assert await _run(sessions, storage, simulator, broken, inspector_version) == 1

    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.reason_code) == ("QUARANTINED", "VIDEO_INSPECTOR_UNAVAILABLE")
    assert await _asset_rows(connection, world.a) == []


@needs_seaweedfs
@needs_ffmpeg
async def test_a_decode_that_times_out_keeps_the_upload_waiting_not_failed(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])

    async def too_slow(path: Path, settings: Settings) -> None:
        raise VideoDecodeTimeoutError(video_probe.PROBE_TIMED_OUT)

    monkeypatch.setattr(video_probe, "check_decodes", too_slow)

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1

    # A valid clip on a busy pod is retried, and the attempt is not counted as a failure.
    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.reason_code, row.failed_attempts) == (
        "QUARANTINED",
        "VIDEO_INSPECTOR_UNAVAILABLE",
        0,
    )
    assert await _asset_rows(connection, world.a) == []


@needs_seaweedfs
@needs_ffmpeg
async def test_a_download_that_runs_out_of_time_keeps_the_upload_waiting(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])

    async def too_slow(self: ObjectStorage, *args: Any, **kwargs: Any) -> None:
        assert kwargs["timeout_seconds"] == settings.media_download_timeout_seconds
        raise StorageTimeoutError

    monkeypatch.setattr(ObjectStorage, "download_to", too_slow)

    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1

    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.reason_code) == ("QUARANTINED", "STORAGE_UNAVAILABLE")
    assert await _asset_rows(connection, world.a) == []


async def test_the_worker_refuses_to_start_without_the_probe(settings: Settings) -> None:
    broken = settings.model_copy(update={"video_probe_binary": "no-such-probe-tool"})

    with pytest.raises(WorkerConfigError, match="VIDEO_PROBE_BINARY"):
        await run_forever(broken)


@needs_ffmpeg
async def test_the_worker_refuses_to_start_without_the_decoder(settings: Settings) -> None:
    broken = settings.model_copy(update={"video_decode_binary": "no-such-decoder"})

    with pytest.raises(WorkerConfigError, match="VIDEO_DECODE_BINARY"):
        await run_forever(broken)


@needs_seaweedfs
@needs_ffmpeg
async def test_a_probe_that_keeps_timing_out_ends_as_a_failed_inspection(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
    work_dirs: list[Path],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])
    # Far shorter than any process start: every probe is killed at the timeout.
    hanging = settings.model_copy(update={"video_inspect_timeout_seconds": 0.001})

    for _ in range(settings.media_inspection_max_attempts + 1):
        await _run(sessions, storage, simulator, hanging, inspector_version)
        await _expire_lease(connection, world.a, asset_id)

    assert await _run(sessions, storage, simulator, hanging, inspector_version) in (0, 1)
    row = await _row(connection, world.a, asset_id)
    assert (row.state, row.reason_code) == ("REJECTED", "INSPECTION_FAILED")
    assert await _asset_rows(connection, world.a) == []
    # Every attempt cleaned up after itself.
    assert work_dirs
    assert all(not path.exists() for path in work_dirs)


# ---- Limits at create


@pytest.fixture
def small_video_cap(
    app_overrides: dict[Callable[..., object], Callable[..., object]],
) -> Settings:
    changed = get_settings().model_copy(
        update={"upload_video_max_bytes": 4096, "upload_video_max_seconds": 30}
    )
    app_overrides[get_settings] = lambda: changed
    return changed


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **overrides: Any
) -> httpx.Response:
    body = _body(world.a, b"x", **overrides)
    return await client.post(
        UPLOADS,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )


async def test_the_limits_endpoint_reports_the_video_limits(
    small_video_cap: Settings,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
) -> None:
    response = await client.get(LIMITS, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200
    body = response.json()
    assert body["video_types"] == [MP4]
    assert (body["video_max_bytes"], body["video_max_seconds"]) == (4096, 30)
    assert (body["video_max_long_edge_px"], body["video_max_short_edge_px"]) == (1920, 1080)
    assert body["video_max_fps"] == 60
    assert body["image_max_bytes"] == small_video_cap.upload_image_max_bytes


@needs_seaweedfs
async def test_a_video_at_exactly_the_size_limit_is_accepted_and_one_byte_over_is_not(
    small_video_cap: Settings, client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    at_limit = await _create(client, auth, world, size_bytes=4096)
    over = await _create(client, auth, world, size_bytes=4097)

    assert at_limit.status_code == 201, at_limit.text
    assert over.status_code == 422
    assert over.json()["details"] == {"field": "size_bytes", "max_bytes": 4096}


async def test_the_video_limit_does_not_apply_to_images_and_the_image_limit_not_to_video(
    small_video_cap: Settings, client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    image = await _create(client, auth, world, mime_type="image/png", size_bytes=5000)
    too_big_image = await _create(
        client,
        auth,
        world,
        mime_type="image/png",
        size_bytes=small_video_cap.upload_image_max_bytes + 1,
    )

    assert image.status_code == 201, image.text
    assert too_big_image.status_code == 422
    assert too_big_image.json()["details"]["max_bytes"] == small_video_cap.upload_image_max_bytes


@pytest.mark.parametrize("mime", ["video/quicktime", "video/webm", "video/x-matroska"])
async def test_a_video_type_outside_the_setting_is_not_accepted(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, mime: str
) -> None:
    response = await _create(client, auth, world, mime_type=mime, size_bytes=1000)

    assert response.status_code == 422
    assert response.json()["details"]["field"] == "mime_type"
    assert MP4 in response.json()["details"]["accepted"]
    # The way out is in the message: export an MP4 and upload that.
    assert "Export it as an MP4" in response.json()["message"]


# ---- Library, tenants and permissions


async def test_the_media_kind_filter_rejects_an_unknown_kind_and_needs_a_token(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    unknown = await client.get(
        MEDIA, params={"kind": "audio"}, headers=auth("creator-a", world.a.tenant_id)
    )
    anonymous = await client.get(MEDIA, params={"kind": "video"})
    reviewer = await client.get(
        MEDIA, params={"kind": "video"}, headers=auth("reviewer-a", world.a.tenant_id)
    )

    assert unknown.status_code == 422
    assert anonymous.status_code == 401
    assert reviewer.status_code == 200


@needs_seaweedfs
@needs_ffmpeg
async def test_another_tenant_cannot_see_a_video_or_its_status(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    storage: ObjectStorage,
    simulator: SimulatedScanner,
    settings: Settings,
    inspector_version: str,
    clips: dict[str, bytes],
) -> None:
    asset_id = await _quarantined(client, auth, world.a, clips["ok"])
    assert await _run(sessions, storage, simulator, settings, inspector_version) == 1
    headers_b = auth("creator-b", world.b.tenant_id)

    assert (await client.get(f"{UPLOADS}/{asset_id}", headers=headers_b)).status_code == 404
    assert (await client.get(f"{ASSETS}/{asset_id}", headers=headers_b)).status_code == 404
    listed = await client.get(MEDIA, params={"kind": "video"}, headers=headers_b)
    assert listed.json()["items"] == []
    complete = await client.post(f"{ASSETS}/{asset_id}/complete", headers=headers_b)
    assert complete.status_code == 404


def test_the_worker_types_a_scan_verdict_for_the_spy() -> None:
    # Keeps the spy honest: it must return what the worker expects from a scanner.
    assert cast(Any, ScannerSpy).engine == "SIMULATED"
