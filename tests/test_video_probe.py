"""Video inspection (NRC-3): the signature check, the ffprobe child process and every limit.

The clips are made by the real ffmpeg (synthetic test patterns, nothing recorded), so the checks
run against what ffprobe really prints. Tests that need the tools skip when they are not
installed; the CI workflow and the worker image must have them (a skip is not a pass).
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.services import video_probe
from app.services.media import MediaRejectedError
from app.services.video_probe import (
    MAX_PROBE_OUTPUT_BYTES,
    VideoDecodeTimeoutError,
    VideoProbeTimeoutError,
    VideoProbeUnavailableError,
    check_audio_decodes,
    check_decodes,
    check_signature,
    inspect_video,
    probe_version,
    run_limited,
)

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffprobe") is None or shutil.which("ffmpeg") is None,
    reason="ffmpeg and ffprobe are not installed",
)

REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
# The generated clip: 2 s, 30 fps, 320x240.
SECONDS = 2
FPS = 30
WIDTH, HEIGHT = 320, 240


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def _ffmpeg(*args: str) -> None:
    subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-y", *args],  # noqa: S607
        check=True,
        timeout=120,
    )


# Clips for the picture-size limits: coded width, coded height and a rotation in degrees that
# the player applies (phones record landscape and mark the clip rotated). Even sizes, because
# the pixel format needs them; short and slow so they are cheap to make.
SIZED_CLIPS: dict[str, tuple[int, int, int]] = {
    "landscape_max": (1920, 1080, 0),
    "portrait_max": (1080, 1920, 0),
    "rotated_to_portrait": (1920, 1080, 90),
    "rotated_to_landscape": (1080, 1920, 270),
    "long_edge_over": (1922, 1080, 0),
    "short_edge_over": (1920, 1082, 0),
    "portrait_long_over": (1080, 1922, 0),
    "portrait_short_over": (1082, 1920, 0),
    "rotated_long_edge_over": (1922, 1080, 90),
}


def _sized_clip(target: Path, width: int, height: int, degrees: int) -> None:
    source = f"testsrc=duration=1:size={width}x{height}:rate=5"
    encoded = target.with_name(target.stem + "-unrotated.mp4")
    _ffmpeg("-f", "lavfi", "-i", source, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(encoded))
    if degrees == 0:
        encoded.replace(target)
        return
    # Rotation is only a display matrix on the stream: the coded size stays as encoded.
    _ffmpeg("-display_rotation", str(degrees), "-i", str(encoded), "-c", "copy", str(target))


def _video_input() -> list[str]:
    return ["-f", "lavfi", "-i", f"testsrc=duration={SECONDS}:size={WIDTH}x{HEIGHT}:rate={FPS}"]


def _audio_input() -> list[str]:
    return ["-f", "lavfi", "-i", f"sine=frequency=440:duration={SECONDS}"]


@pytest.fixture(scope="session")
def clips(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Path]]:
    directory = tmp_path_factory.mktemp("clips")
    made = {
        "ok": directory / "ok.mp4",
        "silent": directory / "silent.mp4",
        "hevc": directory / "hevc.mp4",
        "mov": directory / "clip.mov",
        "mkv": directory / "clip.mkv",
        "two_video": directory / "two_video.mp4",
        "moov_at_end": directory / "moov_at_end.mp4",
        "mp3_audio": directory / "mp3_audio.mp4",
        "opus_audio": directory / "opus_audio.mp4",
        "two_valid_audio": directory / "two_valid_audio.mp4",
        "second_audio_unsupported": directory / "second_audio_unsupported.mp4",
    }
    if shutil.which("ffmpeg") is None:
        yield made
        return
    h264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "aac", "-shortest", str(made["ok"]))
    _ffmpeg(*_video_input(), *h264, str(made["silent"]))
    _ffmpeg(*_video_input(), "-c:v", "libx265", "-pix_fmt", "yuv420p", str(made["hevc"]))
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "aac", str(made["mov"]))
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "aac", str(made["mkv"]))
    _ffmpeg(
        *_video_input(),
        *_video_input(),
        "-map",
        "0:v",
        "-map",
        "1:v",
        *h264,
        str(made["two_video"]),
    )
    # No faststart: the index is written last, so cutting the file short loses it.
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "aac", str(made["moov_at_end"]))
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "libmp3lame", str(made["mp3_audio"]))
    _ffmpeg(*_video_input(), *_audio_input(), *h264, "-c:a", "libopus", str(made["opus_audio"]))
    _ffmpeg(
        *_video_input(),
        *_audio_input(),
        *_audio_input(),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:a",
        *h264,
        "-c:a",
        "aac",
        str(made["two_valid_audio"]),
    )
    _ffmpeg(
        *_video_input(),
        *_audio_input(),
        *_audio_input(),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:a",
        *h264,
        "-c:a:0",
        "aac",
        "-c:a:1",
        "libopus",
        str(made["second_audio_unsupported"]),
    )
    for name, (width, height, turns) in SIZED_CLIPS.items():
        made[name] = directory / f"{name}.mp4"
        _sized_clip(made[name], width, height, turns)
    yield made


async def _inspect(path: Path, **overrides: Any) -> video_probe.VideoInfo:
    return await inspect_video(path, _settings(**overrides), inspector_version="test-1.0")


# A fragment of each refusal's message, so a raise is matched by what it says.
MESSAGES = {
    "VIDEO_TOO_LONG": "longer than the limit",
    "VIDEO_TOO_MANY_FRAMES": "frame",
    "MEDIA_TOO_LARGE": "resolution",
    "VIDEO_UNSUPPORTED_CODEC": "codec",
    "VIDEO_UNSUPPORTED_CONTAINER": "format is not supported|more than one|too many tracks",
    "VIDEO_CORRUPT": "not a valid, complete video",
    "MEDIA_EMPTY": "empty",
}


async def _rejected(path: Path, code: str, **overrides: Any) -> None:
    with pytest.raises(MediaRejectedError, match=MESSAGES[code]) as raised:
        await _inspect(path, **overrides)
    assert raised.value.code == code


def test_the_video_tools_are_installed_when_running_in_ci() -> None:
    # Every inspection test above skips without the tools, and a skip is not a pass: on CI the
    # missing tools must fail the run instead.
    if os.environ.get("CI") is None:
        pytest.skip("not running in CI")
    assert shutil.which("ffprobe") is not None
    assert shutil.which("ffmpeg") is not None


# ---- What a good file gives


@needs_ffmpeg
async def test_a_valid_clip_reports_everything_inspection_found(clips: dict[str, Path]) -> None:
    info = await _inspect(clips["ok"])

    assert info.mime_type == "video/mp4"
    assert info.container == "mp4"
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.has_audio is True
    assert info.duration_ms == SECONDS * 1000
    assert float(info.frame_rate) == FPS
    assert (info.width_px, info.height_px) == (WIDTH, HEIGHT)
    assert (info.inspector, info.inspector_version) == ("ffprobe", "test-1.0")


@needs_ffmpeg
async def test_a_silent_clip_is_valid_and_says_so(clips: dict[str, Path]) -> None:
    info = await _inspect(clips["silent"])

    assert (info.has_audio, info.audio_codec) == (False, None)


@needs_ffmpeg
async def test_the_probe_tool_version_is_read_from_the_tool() -> None:
    version = await probe_version("ffprobe", timeout_seconds=30)

    assert version
    assert len(version) <= 64


# ---- Limits: at the limit passes, one past it is refused


@needs_ffmpeg
async def test_duration_at_the_limit_passes_and_one_second_less_is_refused(
    clips: dict[str, Path],
) -> None:
    assert (await _inspect(clips["ok"], upload_video_max_seconds=SECONDS)).duration_ms == 2000
    await _rejected(clips["ok"], "VIDEO_TOO_LONG", upload_video_max_seconds=SECONDS - 1)


@needs_ffmpeg
async def test_frame_rate_at_the_limit_passes_and_one_below_is_refused(
    clips: dict[str, Path],
) -> None:
    await _inspect(clips["ok"], upload_video_max_fps=FPS)
    await _rejected(clips["ok"], "VIDEO_TOO_MANY_FRAMES", upload_video_max_fps=FPS - 1)


@needs_ffmpeg
async def test_total_frames_at_the_limit_pass_and_one_fewer_is_refused(
    clips: dict[str, Path],
) -> None:
    await _inspect(clips["ok"], upload_video_max_frames=SECONDS * FPS)
    await _rejected(clips["ok"], "VIDEO_TOO_MANY_FRAMES", upload_video_max_frames=SECONDS * FPS - 1)


@needs_ffmpeg
async def test_each_picture_edge_at_the_limit_passes_and_one_pixel_less_is_refused(
    clips: dict[str, Path],
) -> None:
    await _inspect(
        clips["ok"], upload_video_max_long_edge=WIDTH, upload_video_max_short_edge=HEIGHT
    )
    await _rejected(
        clips["ok"],
        "MEDIA_TOO_LARGE",
        upload_video_max_long_edge=WIDTH - 1,
        upload_video_max_short_edge=HEIGHT - 1,
    )
    await _rejected(
        clips["ok"],
        "MEDIA_TOO_LARGE",
        upload_video_max_long_edge=WIDTH,
        upload_video_max_short_edge=HEIGHT - 1,
    )


# ---- The pilot limits as shipped: landscape up to 1920x1080, portrait up to 1080x1920


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "displayed"),
    [
        ("landscape_max", (1920, 1080)),
        ("portrait_max", (1080, 1920)),
        # Coded landscape but marked rotated: reported as the viewer sees it.
        ("rotated_to_portrait", (1080, 1920)),
        ("rotated_to_landscape", (1920, 1080)),
    ],
)
async def test_the_default_limits_accept_landscape_and_portrait_at_their_maximum(
    clips: dict[str, Path], name: str, displayed: tuple[int, int]
) -> None:
    info = await _inspect(clips[name])

    assert (info.width_px, info.height_px) == displayed


@needs_ffmpeg
@pytest.mark.parametrize(
    "name",
    [
        "long_edge_over",
        "short_edge_over",
        "portrait_long_over",
        "portrait_short_over",
        "rotated_long_edge_over",
    ],
)
async def test_one_step_past_the_default_picture_limits_is_refused(
    clips: dict[str, Path], name: str
) -> None:
    await _rejected(clips[name], "MEDIA_TOO_LARGE")


# ---- Hostile and unsupported files


@needs_ffmpeg
async def test_a_codec_outside_the_allowlist_is_refused(clips: dict[str, Path]) -> None:
    await _rejected(clips["hevc"], "VIDEO_UNSUPPORTED_CODEC")


@needs_ffmpeg
async def test_an_audio_codec_outside_the_allowlist_is_refused(clips: dict[str, Path]) -> None:
    await _rejected(clips["opus_audio"], "VIDEO_UNSUPPORTED_CODEC")


@needs_ffmpeg
async def test_mp3_audio_is_accepted(clips: dict[str, Path]) -> None:
    assert (await _inspect(clips["mp3_audio"])).audio_codec == "mp3"


@needs_ffmpeg
async def test_a_second_audio_track_is_refused_even_when_both_are_supported(
    clips: dict[str, Path],
) -> None:
    # The asset records one audio codec, so two valid tracks are refused, not picked between.
    await _rejected(clips["two_valid_audio"], "VIDEO_UNSUPPORTED_CONTAINER")


@needs_ffmpeg
async def test_an_unsupported_second_audio_track_is_refused(clips: dict[str, Path]) -> None:
    await _rejected(clips["second_audio_unsupported"], "VIDEO_UNSUPPORTED_CONTAINER")


@needs_ffmpeg
@pytest.mark.parametrize("name", ["mov", "mkv"])
async def test_another_container_is_refused_before_the_probe_runs(
    clips: dict[str, Path], name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A QuickTime file shares ffprobe's mp4 demuxer; only its brand tells it apart.
    async def never(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("the probe must not run for this file")

    monkeypatch.setattr(video_probe, "run_limited", never)

    await _rejected(clips[name], "VIDEO_UNSUPPORTED_CONTAINER")


@needs_ffmpeg
async def test_a_second_picture_track_is_refused(clips: dict[str, Path]) -> None:
    await _rejected(clips["two_video"], "VIDEO_UNSUPPORTED_CONTAINER")


@needs_ffmpeg
async def test_a_file_cut_short_before_its_index_is_corrupt(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    whole = clips["moov_at_end"].read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole[: len(whole) // 2])

    await _rejected(cut, "VIDEO_CORRUPT")


@needs_ffmpeg
async def test_an_mp4_header_followed_by_garbage_is_corrupt(tmp_path: Path) -> None:
    fake = tmp_path / "fake.mp4"
    fake.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(range(256)) * 8)

    await _rejected(fake, "VIDEO_CORRUPT")


async def test_an_empty_file_is_refused(tmp_path: Path) -> None:
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")

    await _rejected(empty, "MEDIA_EMPTY")


@pytest.mark.parametrize(
    "content",
    [
        b"\x89PNG\r\n\x1a\n" + bytes(64),
        b"just text, no video here",
        b"\x00\x00\x00\x18ftyp",
    ],
    ids=["png", "text", "short-header"],
)
async def test_other_content_is_refused_by_its_signature(tmp_path: Path, content: bytes) -> None:
    other = tmp_path / "other.mp4"
    other.write_bytes(content)

    with pytest.raises(MediaRejectedError, match="not supported") as raised:
        check_signature(other)
    assert raised.value.code == "VIDEO_UNSUPPORTED_CONTAINER"


# ---- The child process


async def test_a_probe_that_hangs_is_killed_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[asyncio.subprocess.Process] = []
    real = asyncio.create_subprocess_exec

    async def capture(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    with pytest.raises(VideoProbeTimeoutError, match="timed out"):
        await run_limited(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout_seconds=0.5,
            max_output=1024,
        )

    assert len(started) == 1
    # Killed and reaped, not left running.
    assert started[0].returncode is not None


async def test_output_past_the_cap_stops_and_kills_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[asyncio.subprocess.Process] = []
    real = asyncio.create_subprocess_exec

    async def capture(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    endless = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()"

    with pytest.raises(MediaRejectedError, match="not a valid") as raised:
        await run_limited([sys.executable, "-c", endless], timeout_seconds=30, max_output=100_000)

    assert raised.value.code == "VIDEO_CORRUPT"
    assert started[0].returncode is not None


async def test_a_probe_that_exits_with_an_error_means_the_file_is_corrupt() -> None:
    with pytest.raises(MediaRejectedError, match="not a valid") as raised:
        await run_limited(
            [sys.executable, "-c", "raise SystemExit(1)"], timeout_seconds=30, max_output=1024
        )

    assert raised.value.code == "VIDEO_CORRUPT"


async def test_a_missing_probe_tool_is_unavailable_not_corrupt(tmp_path: Path) -> None:
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2")

    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await inspect_video(
            clip,
            _settings(video_probe_binary="no-such-probe-tool"),
            inspector_version="test-1.0",
        )
    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await probe_version("no-such-probe-tool", timeout_seconds=5)


async def test_the_probe_opens_only_local_files_and_gets_no_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-not-a-secret")
    seen: dict[str, Any] = {}

    async def fake(
        argv: list[str], *, timeout_seconds: float, max_output: int, memory_bytes: int | None = None
    ) -> bytes:
        seen["argv"] = argv
        seen["memory_bytes"] = memory_bytes
        raise VideoProbeUnavailableError(video_probe.PROBE_UNAVAILABLE)

    monkeypatch.setattr(video_probe, "run_limited", fake)
    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await inspect_video(clip, _settings(), inspector_version="test-1.0")

    argv = seen["argv"]
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-i") + 1] == f"file:{clip}"
    assert seen["memory_bytes"] == _settings().video_tool_memory_bytes
    assert "AWS_SECRET_ACCESS_KEY" not in video_probe._child_env()


# ---- The decode check: damage the headers do not show


@needs_ffmpeg
async def test_a_clip_with_damaged_picture_data_is_refused_as_corrupt(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    # The index sits after the media data in this clip, so damage in the middle leaves every
    # header intact: the probe alone would accept it.
    data = bytearray(clips["ok"].read_bytes())
    middle = len(data) // 3
    data[middle : middle + 2000] = b"\xab" * 2000
    damaged = tmp_path / "damaged.mp4"
    damaged.write_bytes(bytes(data))
    assert (await _inspect_headers_only(damaged)).video_codec == "h264"

    await _rejected(damaged, "VIDEO_CORRUPT")


async def _inspect_headers_only(path: Path) -> video_probe.VideoInfo:
    # What inspection reported before the decode step existed: the probe and the limits.
    output = await run_limited(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-i",
            f"file:{path}",
        ],
        timeout_seconds=30,
        max_output=MAX_PROBE_OUTPUT_BYTES,
    )
    return video_probe.evaluate(output, _settings(), inspector_version="test-1.0")


@needs_ffmpeg
async def test_a_clip_cut_in_the_middle_of_its_media_data_is_refused(
    clips: dict[str, Path], tmp_path: Path
) -> None:
    # Index first (faststart), then half the media data: complete headers, missing picture data.
    fast = tmp_path / "fast.mp4"
    _ffmpeg("-i", str(clips["ok"]), "-c", "copy", "-movflags", "+faststart", str(fast))
    whole = fast.read_bytes()
    cut = tmp_path / "cut_media.mp4"
    cut.write_bytes(whole[: len(whole) * 3 // 4])

    await _rejected(cut, "VIDEO_CORRUPT")


async def test_a_decode_that_times_out_is_retryable_but_a_stuck_probe_is_a_failed_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def killed(argv: list[str], **kwargs: Any) -> bytes:
        raise VideoProbeTimeoutError(video_probe.PROBE_TIMED_OUT)

    monkeypatch.setattr(video_probe, "run_limited", killed)

    with pytest.raises(VideoDecodeTimeoutError, match="timed out") as raised:
        await check_decodes(tmp_path / "a.mp4", _settings())
    # The decode of a clip inside every limit is bounded work, so it is handled like an outage;
    # the header probe keeps the crash path (a failed attempt) for a file that hangs it.
    assert isinstance(raised.value, VideoProbeUnavailableError)
    assert not issubclass(VideoProbeTimeoutError, VideoProbeUnavailableError)


async def test_a_missing_decoder_is_unavailable_not_corrupt(tmp_path: Path) -> None:
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"\x00")

    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await check_decodes(clip, _settings(video_decode_binary="no-such-decoder"))


# ---- The audio decode check (the video job runs it before it pays for a transcription)


@needs_ffmpeg
async def test_the_sound_of_an_intact_clip_decodes(clips: dict[str, Path]) -> None:
    await check_audio_decodes(clips["ok"], _settings())


@needs_ffmpeg
async def test_damaged_sound_data_is_refused_as_corrupt(tmp_path: Path) -> None:
    # A file of sound alone: damage in the middle of the data is damage in the sound.
    good = tmp_path / "sound.m4a"
    _ffmpeg(*_audio_input(), "-c:a", "aac", str(good))
    data = bytearray(good.read_bytes())
    middle = len(data) // 2
    data[middle : middle + 1500] = b"\xab" * 1500
    damaged = tmp_path / "damaged.m4a"
    damaged.write_bytes(bytes(data))

    with pytest.raises(MediaRejectedError, match="not a valid") as raised:
        await check_audio_decodes(damaged, _settings())

    assert raised.value.code == "VIDEO_CORRUPT"


@needs_ffmpeg
async def test_a_clip_without_sound_has_nothing_to_decode_and_is_refused(
    clips: dict[str, Path],
) -> None:
    # The job only asks for a clip that has sound; a silent one is not "sound that decodes".
    with pytest.raises(MediaRejectedError, match="not a valid"):
        await check_audio_decodes(clips["silent"], _settings())


async def test_a_missing_decoder_for_the_audio_check_is_unavailable_not_corrupt(
    tmp_path: Path,
) -> None:
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"\x00")

    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await check_audio_decodes(clip, _settings(video_decode_binary="no-such-decoder"))


async def test_the_audio_check_decodes_only_the_first_audio_track_to_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def fake(argv: list[str], **kwargs: Any) -> bytes:
        seen["argv"] = argv
        return b""

    monkeypatch.setattr(video_probe, "run_limited", fake)
    await check_audio_decodes(tmp_path / "a.mp4", _settings())

    argv = seen["argv"]
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert "-xerror" in argv
    assert argv[argv.index("-map") + 1] == "0:a:0"
    assert "-vn" in argv
    assert argv[-3:] == ["-f", "null", "-"]


async def test_the_audio_check_timing_out_is_unavailable_and_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(argv: list[str], **kwargs: Any) -> bytes:
        raise VideoProbeTimeoutError("timed out")

    monkeypatch.setattr(video_probe, "run_limited", slow)

    with pytest.raises(VideoDecodeTimeoutError, match="timed out"):
        await check_audio_decodes(tmp_path / "a.mp4", _settings())


async def test_the_decoder_is_local_only_bounded_and_stops_at_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "a.mp4"
    seen: dict[str, Any] = {}

    async def fake(
        argv: list[str], *, timeout_seconds: float, max_output: int, memory_bytes: int | None = None
    ) -> bytes:
        seen.update(argv=argv, timeout=timeout_seconds, memory=memory_bytes)
        return b""

    monkeypatch.setattr(video_probe, "run_limited", fake)
    settings = _settings(video_decode_timeout_seconds=77, video_tool_memory_bytes=300_000_000)

    await check_decodes(clip, settings)

    argv = seen["argv"]
    assert argv[0] == "ffmpeg"
    assert "-xerror" in argv
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-i") + 1] == f"file:{clip}"
    assert argv[-3:] == ["-f", "null", "-"]
    assert (seen["timeout"], seen["memory"]) == (77, 300_000_000)


async def test_a_clip_over_a_limit_is_refused_before_it_is_decoded(
    clips: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    decoded: list[Path] = []

    async def spy(path: Path, settings: Settings) -> None:
        decoded.append(path)

    monkeypatch.setattr(video_probe, "check_decodes", spy)

    await _rejected(clips["ok"], "VIDEO_TOO_LONG", upload_video_max_seconds=1)
    assert decoded == []


# ---- Frame rate: the average, not the least common multiple of a variable-rate stream


def _probe_output(**video: Any) -> bytes:
    stream = {
        "codec_type": "video",
        "codec_name": "h264",
        "width": WIDTH,
        "height": HEIGHT,
        "r_frame_rate": "30/1",
        "avg_frame_rate": "30/1",
        "duration": "2.000000",
        **video,
    }
    document = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "2.000000"},
        "streams": [stream],
    }
    return json.dumps(document).encode()


def _evaluate(output: bytes, **overrides: Any) -> video_probe.VideoInfo:
    return video_probe.evaluate(output, _settings(**overrides), inspector_version="test-1.0")


def test_a_variable_rate_clip_is_judged_by_its_average_rate() -> None:
    # r_frame_rate says 90000/1 (the rate that can place every timestamp); the viewer sees 30.
    info = _evaluate(_probe_output(r_frame_rate="90000/1", avg_frame_rate="30/1"))

    assert info.frame_rate == Decimal("30.000")


def test_an_average_rate_over_the_limit_is_refused_even_when_the_nominal_one_is_low() -> None:
    with pytest.raises(MediaRejectedError, match="frame rate") as raised:
        _evaluate(_probe_output(r_frame_rate="30/1", avg_frame_rate="61/1"))
    assert raised.value.code == "VIDEO_TOO_MANY_FRAMES"
    assert _evaluate(_probe_output(avg_frame_rate="60/1")).frame_rate == Decimal("60.000")


@pytest.mark.parametrize("average", ["0/0", "0/1", None])
def test_without_a_usable_average_the_nominal_rate_is_used(average: str | None) -> None:
    info = _evaluate(_probe_output(r_frame_rate="25/1", avg_frame_rate=average))

    assert info.frame_rate == Decimal("25.000")


def test_no_usable_rate_at_all_is_corrupt() -> None:
    with pytest.raises(MediaRejectedError, match="not a valid") as raised:
        _evaluate(_probe_output(r_frame_rate="0/0", avg_frame_rate="0/0"))
    assert raised.value.code == "VIDEO_CORRUPT"


# ---- The memory limit of the children


def test_a_posix_child_starts_through_the_shells_limit_and_arguments_stay_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(video_probe, "os", SimpleNamespace(name="posix", environ=os.environ))
    hostile = "a b; rm -rf /; $(id)"

    argv = video_probe._with_memory_limit(["tool", hostile], 2_147_483_648)

    # The limit is in KiB, and the hostile text is one argument to the tool ("$@"), never part of
    # the script.
    assert argv == ["/bin/sh", "-c", video_probe._ULIMIT_SCRIPT, "sh", "2097152", "tool", hostile]
    assert hostile not in video_probe._ULIMIT_SCRIPT


@pytest.mark.parametrize("system", ["posix", "nt"])
def test_without_a_limit_or_off_posix_the_command_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    monkeypatch.setattr(video_probe, "os", SimpleNamespace(name=system, environ=os.environ))
    argv = ["tool", "x"]

    assert video_probe._with_memory_limit(argv, None) is argv
    if system == "nt":
        assert video_probe._with_memory_limit(argv, 1_000_000_000) is argv


needs_posix_shell = pytest.mark.skipif(
    os.name != "posix", reason="the address-space limit needs a POSIX shell; CI runs on Linux"
)


@needs_posix_shell
async def test_a_child_that_needs_more_memory_than_its_limit_fails() -> None:
    grab = "x = bytearray(1 << 30); print('allocated')"

    with pytest.raises(MediaRejectedError, match="not a valid") as raised:
        await run_limited(
            [sys.executable, "-c", grab],
            timeout_seconds=30,
            max_output=1024,
            memory_bytes=512 * 1024 * 1024,
        )
    assert raised.value.code == "VIDEO_CORRUPT"
    # The same program is fine when the limit is above what it needs.
    assert b"allocated" in await run_limited(
        [sys.executable, "-c", grab],
        timeout_seconds=30,
        max_output=1024,
        memory_bytes=4 * 1024 * 1024 * 1024,
    )


@needs_posix_shell
async def test_a_missing_tool_under_the_shell_limit_is_unavailable_not_corrupt() -> None:
    with pytest.raises(VideoProbeUnavailableError, match="not available"):
        await run_limited(
            ["no-such-probe-tool"], timeout_seconds=5, max_output=1024, memory_bytes=1 << 30
        )


def test_the_probe_output_cap_is_far_above_a_normal_clips_output() -> None:
    assert MAX_PROBE_OUTPUT_BYTES >= 65_536
