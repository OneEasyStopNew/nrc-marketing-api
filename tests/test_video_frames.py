"""Keyframe sampling (NRC-9): which instants are sampled, the ffmpeg command, the size bounds and
the cleanup, with a fake runner (the real one is the upload probe's, tested in test_video_probe),
and one run of the real ffmpeg on a generated clip that skips when ffmpeg is not installed.
"""

import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import VideoFrameError, VideoToolUnavailableError
from app.services import video_frames
from app.services.media import MediaRejectedError
from app.services.video_frames import (
    JPEG_QSCALE,
    MAX_FRAME_BYTES,
    Sampling,
    sample_frames,
)
from app.services.video_probe import (
    MAX_PROBE_OUTPUT_BYTES,
    VideoProbeTimeoutError,
    VideoProbeUnavailableError,
)

REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
CLIP = Path("synthetic-clip.mp4")


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


class FakeRunner:
    """Stands in for video_probe.run_limited: writes the frames ffmpeg would, or fails."""

    def __init__(
        self,
        *,
        produce: int | None = None,
        frame_bytes: int = 10,
        error: Exception | None = None,
    ) -> None:
        self.produce = produce
        self.frame_bytes = frame_bytes
        self.error = error
        self.argv: list[str] = []
        self.options: dict[str, Any] = {}
        self.directory: Path | None = None

    async def __call__(
        self,
        argv: list[str],
        *,
        timeout_seconds: float,
        max_output: int,
        memory_bytes: int | None = None,
    ) -> bytes:
        self.argv = argv
        self.options = {
            "timeout_seconds": timeout_seconds,
            "max_output": max_output,
            "memory_bytes": memory_bytes,
        }
        pattern = argv[-1]
        self.directory = Path(pattern).parent
        if self.error is not None:
            raise self.error
        wanted = int(argv[argv.index("-frames:v") + 1])
        self._write(pattern, wanted if self.produce is None else self.produce)
        return b""

    def _write(self, pattern: str, count: int) -> None:
        for number in range(1, count + 1):
            Path(pattern % number).write_bytes(bytes([number % 256]) * self.frame_bytes)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(video_frames, "run_limited", fake)
    return fake


def _frames_asked(runner: FakeRunner) -> int:
    return int(runner.argv[runner.argv.index("-frames:v") + 1])


# ---- the instants


@pytest.mark.parametrize(
    ("duration_ms", "asked"),
    [(2999, 3), (3000, 4), (3001, 4), (999, 1), (1000, 2), (1, 1)],
    ids=[
        "one under 3 s",
        "exactly 3 s",
        "one over 3 s",
        "under one interval",
        "one interval",
        "1 ms",
    ],
)
async def test_no_instant_is_past_the_end_of_the_clip(
    runner: FakeRunner, duration_ms: int, asked: int
) -> None:
    sampling = await sample_frames(CLIP, duration_ms=duration_ms, settings=_settings())

    assert _frames_asked(runner) == asked
    assert [frame.ms for frame in sampling.frames] == [n * 1000 for n in range(asked)]
    assert all(frame.ms <= duration_ms for frame in sampling.frames)
    assert not sampling.truncated


@pytest.mark.parametrize(
    ("duration_ms", "max_count", "asked", "skipped"),
    [
        (3000, 4, 4, 0),  # exactly at the cap
        (4000, 4, 4, 1),  # one instant over
        (3000, 3, 3, 1),
        (90_000, 120, 91, 0),  # the pilot limits: a 90 s clip at 1 s fits
        (90_000, 60, 60, 31),
        (3000, 1, 1, 3),
    ],
    ids=["at the cap", "one over the cap", "cap 3", "90 s fits", "90 s over 60", "cap 1"],
)
async def test_the_count_cap_ends_the_sampling_and_says_how_many_were_left_out(
    runner: FakeRunner, duration_ms: int, max_count: int, asked: int, skipped: int
) -> None:
    sampling = await sample_frames(
        CLIP, duration_ms=duration_ms, settings=_settings(video_keyframe_max_count=max_count)
    )

    assert _frames_asked(runner) == asked
    assert len(sampling.frames) == asked
    assert sampling.skipped_count == skipped
    assert sampling.truncated is (skipped > 0)


async def test_each_frame_is_reported_at_the_requested_instant_with_its_own_bytes(
    runner: FakeRunner,
) -> None:
    sampling = await sample_frames(
        CLIP, duration_ms=2000, settings=_settings(video_keyframe_interval_ms=500)
    )

    assert [frame.ms for frame in sampling.frames] == [0, 500, 1000, 1500, 2000]
    # The k-th file is the k-th instant: each frame carries its own bytes.
    assert [frame.jpeg[0] for frame in sampling.frames] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ("duration_ms", "max_count", "covered"),
    [(3000, 120, 3000), (2500, 120, 2500), (3000, 3, 3000), (90_000, 60, 60_000)],
    ids=["whole clip", "partial last interval", "cap reaches the end", "cap stops early"],
)
async def test_covered_ms_is_how_much_of_the_clip_the_frames_stand_for(
    runner: FakeRunner, duration_ms: int, max_count: int, covered: int
) -> None:
    sampling = await sample_frames(
        CLIP, duration_ms=duration_ms, settings=_settings(video_keyframe_max_count=max_count)
    )

    assert sampling.covered_ms == covered


async def test_a_missing_frame_at_the_very_end_is_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ffmpeg may have no frame at an instant exactly at the end; the sampling ends one earlier.
    fake = FakeRunner(produce=3)
    monkeypatch.setattr(video_frames, "run_limited", fake)

    sampling = await sample_frames(CLIP, duration_ms=3000, settings=_settings())

    assert [frame.ms for frame in sampling.frames] == [0, 1000, 2000]
    assert sampling.covered_ms == 3000
    assert not sampling.truncated


@pytest.mark.parametrize(
    ("duration_ms", "produced", "covered"),
    [
        (3046, 3, 3046),  # audio padding: the container is 46 ms longer than the picture
        (3249, 3, 3249),  # the largest tolerated padding
        (3250, 3, 3000),  # a picture that stops 250 ms early is not padding
        (3999, 3, 3000),  # nearly an interval of missing picture
        (4000, 3, 3000),  # a whole interval is missing
    ],
    ids=[
        "46 ms of padding",
        "largest padding",
        "250 ms short",
        "just under one interval",
        "one interval",
    ],
)
async def test_a_container_a_little_longer_than_its_picture_is_still_fully_covered(
    monkeypatch: pytest.MonkeyPatch, duration_ms: int, produced: int, covered: int
) -> None:
    # Real MP4s often have audio a few tens of ms longer than the picture (AAC padding), so the
    # last frame the tool can give ends before the container does. That tail is not an unexamined
    # stretch, but a picture that stops 250 ms or more early still is (live run, 84 s clip:
    # 84.046 s vs 84.000 s).
    monkeypatch.setattr(video_frames, "run_limited", FakeRunner(produce=produced))

    sampling = await sample_frames(CLIP, duration_ms=duration_ms, settings=_settings())

    assert sampling.covered_ms == covered
    assert sampling.skipped_count == 0


async def test_no_frames_from_the_tool_fails_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video_frames, "run_limited", FakeRunner(produce=0))

    with pytest.raises(VideoFrameError, match="No frames"):
        await sample_frames(CLIP, duration_ms=3000, settings=_settings())


@pytest.mark.parametrize("duration_ms", [0, -1])
async def test_a_clip_without_a_length_is_refused_before_ffmpeg_runs(
    runner: FakeRunner, duration_ms: int
) -> None:
    with pytest.raises(VideoFrameError, match="no length"):
        await sample_frames(CLIP, duration_ms=duration_ms, settings=_settings())

    assert runner.argv == []


# ---- the command


@pytest.mark.parametrize(
    ("interval", "rate"), [(250, "1000/250"), (1000, "1000/1000"), (10_000, "1000/10000")]
)
async def test_the_command_samples_at_the_interval_and_shrinks_to_the_upload_long_edge(
    runner: FakeRunner, interval: int, rate: str
) -> None:
    settings = _settings(video_keyframe_interval_ms=interval, upload_video_max_long_edge=1280)

    await sample_frames(CLIP, duration_ms=2000, settings=settings)

    argv = runner.argv
    assert argv[0] == settings.video_decode_binary
    # The file is opened as a local file only, and its path is one argument, never shell text.
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-i") + 1] == f"file:{CLIP}"
    video_filter = argv[argv.index("-vf") + 1]
    assert f"fps=fps={rate}:start_time=0:round=up" in video_filter
    assert "w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease" in video_filter
    assert argv[argv.index("-q:v") + 1] == str(JPEG_QSCALE)
    assert {"-an", "-sn", "-dn", "-nostdin"} <= set(argv)
    # Frames land in a temp directory of their own, in name order.
    assert Path(argv[-1]).name == "frame_%04d.jpg"


async def test_ffmpeg_runs_under_the_decode_timeout_and_the_memory_limit(
    runner: FakeRunner,
) -> None:
    settings = _settings(video_decode_timeout_seconds=45, video_tool_memory_bytes=536_870_912)

    await sample_frames(CLIP, duration_ms=2000, settings=settings)

    assert runner.options == {
        "timeout_seconds": 45,
        "max_output": MAX_PROBE_OUTPUT_BYTES,
        "memory_bytes": 536_870_912,
    }


# ---- sizes, failures and cleanup


async def test_a_frame_at_the_size_limit_is_returned_and_one_byte_more_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at_limit = FakeRunner(frame_bytes=MAX_FRAME_BYTES)
    monkeypatch.setattr(video_frames, "run_limited", at_limit)
    sampling = await sample_frames(CLIP, duration_ms=500, settings=_settings())
    assert len(sampling.frames[0].jpeg) == MAX_FRAME_BYTES

    over = FakeRunner(frame_bytes=MAX_FRAME_BYTES + 1)
    monkeypatch.setattr(video_frames, "run_limited", over)
    with pytest.raises(VideoFrameError, match="over 3500000 bytes"):
        await sample_frames(CLIP, duration_ms=500, settings=_settings())


async def test_the_temp_directory_is_removed_after_success(runner: FakeRunner) -> None:
    await sample_frames(CLIP, duration_ms=2000, settings=_settings())

    assert runner.directory is not None
    assert not runner.directory.exists()


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (MediaRejectedError("VIDEO_CORRUPT", "bad"), VideoFrameError, "could not be taken"),
        (VideoProbeTimeoutError("timed out"), VideoToolUnavailableError, "timed out"),
        (VideoProbeUnavailableError("missing"), VideoToolUnavailableError, "not available"),
    ],
    ids=["tool refused the clip", "timeout, child killed by the runner", "tool missing"],
)
async def test_a_failed_run_raises_a_typed_error_and_still_removes_the_temp_directory(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[Exception], message: str
) -> None:
    fake = FakeRunner(error=error)
    monkeypatch.setattr(video_frames, "run_limited", fake)

    with pytest.raises(expected, match=message):
        await sample_frames(CLIP, duration_ms=2000, settings=_settings())

    assert fake.directory is not None
    assert not fake.directory.exists()


async def test_a_timeout_is_retryable_and_a_refused_clip_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        video_frames, "run_limited", FakeRunner(error=VideoProbeTimeoutError("timed out"))
    )
    with pytest.raises(VideoToolUnavailableError, match="timed out") as slow:
        await sample_frames(CLIP, duration_ms=2000, settings=_settings())
    monkeypatch.setattr(
        video_frames, "run_limited", FakeRunner(error=MediaRejectedError("VIDEO_CORRUPT", "bad"))
    )
    with pytest.raises(VideoFrameError, match="could not be taken") as refused:
        await sample_frames(CLIP, duration_ms=2000, settings=_settings())

    assert (slow.value.retryable, slow.value.code) == (True, "VIDEO_TOOL_UNAVAILABLE")
    assert (refused.value.retryable, refused.value.code) == (False, "VIDEO_FRAME_INVALID")


async def test_the_temp_directory_is_removed_when_a_frame_is_over_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRunner(frame_bytes=MAX_FRAME_BYTES + 1)
    monkeypatch.setattr(video_frames, "run_limited", fake)

    with pytest.raises(VideoFrameError, match="over 3500000 bytes"):
        await sample_frames(CLIP, duration_ms=2000, settings=_settings())

    assert fake.directory is not None
    assert not fake.directory.exists()


# ---- the settings


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("video_keyframe_interval_ms", 250),
        ("video_keyframe_interval_ms", 10_000),
        ("video_keyframe_max_count", 1),
        ("video_keyframe_max_count", 600),
    ],
)
def test_a_setting_at_its_limit_loads(name: str, value: int) -> None:
    assert getattr(_settings(**{name: value}), name) == value


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("video_keyframe_interval_ms", 249),
        ("video_keyframe_interval_ms", 10_001),
        ("video_keyframe_max_count", 0),
        ("video_keyframe_max_count", 601),
    ],
)
def test_a_setting_one_past_its_limit_is_refused(name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})


def test_the_defaults_see_a_three_second_disclosure_about_three_times() -> None:
    settings = _settings()

    assert (settings.video_keyframe_interval_ms, settings.video_keyframe_max_count) == (1000, 120)


# ---- the real ffmpeg

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg is not installed (the reviewer runs it in Docker)",
)


@pytest.fixture(scope="module")
def two_color_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # 3 s at 10 fps, 320x240: red until 1.5 s, then blue. No B-frames, so the first frame is at 0.
    target = tmp_path_factory.mktemp("clip") / "two-colors.mp4"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:r=10:d=1.5",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:r=10:d=1.5",
            "-filter_complex",
            "concat=n=2:v=1:a=0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-bf",
            "0",
            str(target),
        ],
        check=True,
        timeout=60,
    )
    return target


def _color_at(sampling: Sampling, ms: int) -> tuple[int, int, int]:
    frame = next(frame for frame in sampling.frames if frame.ms == ms)
    picture = Image.open(BytesIO(frame.jpeg)).convert("RGB")
    pixel = picture.getpixel((picture.width // 2, picture.height // 2))
    assert isinstance(pixel, tuple)
    return pixel[0], pixel[1], pixel[2]


@needs_ffmpeg
async def test_real_ffmpeg_samples_the_frame_on_screen_at_each_instant(
    two_color_clip: Path,
) -> None:
    settings = _settings(video_keyframe_interval_ms=500)

    sampling = await sample_frames(two_color_clip, duration_ms=3000, settings=settings)

    # 0, 500 ... 3000; ffmpeg may have no frame at exactly the end.
    assert [frame.ms for frame in sampling.frames] == [n * 500 for n in range(len(sampling.frames))]
    assert len(sampling.frames) >= 6
    assert not sampling.truncated
    red = _color_at(sampling, 1000)
    # The change happens at 1.5 s: the frame on screen at 1500 ms is already blue.
    blue = _color_at(sampling, 1500)
    assert (red[0] > 200, red[2] < 80) == (True, True)
    assert (blue[2] > 200, blue[0] < 80) == (True, True)


@pytest.fixture(scope="module")
def variable_rate_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # 4 s with irregular frame times: red at 20 fps (0 to 0.5 s), then green as one frame per
    # second (frames at 0.5, 1.5 and 2.5 s, each held for a second), then blue at 20 fps (3.5 s on).
    target = tmp_path_factory.mktemp("clip") / "variable-rate.mp4"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:r=20:d=0.5",
            "-f",
            "lavfi",
            "-i",
            "color=c=green:s=320x240:r=1:d=2.5",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:r=20:d=0.5",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-bf",
            "0",
            str(target),
        ],
        check=True,
        timeout=60,
    )
    return target


@needs_ffmpeg
async def test_real_ffmpeg_samples_a_variable_frame_rate_clip_at_the_original_instants(
    variable_rate_clip: Path,
) -> None:
    sampling = await sample_frames(variable_rate_clip, duration_ms=4000, settings=_settings())

    # One frame per second from 0 in the clip's own timebase, though the frames themselves come at
    # 20 fps, then 1 fps, then 20 fps (and ffmpeg may have no frame at exactly 4000 ms).
    assert [frame.ms for frame in sampling.frames][:4] == [0, 1000, 2000, 3000]
    assert not sampling.truncated
    assert sampling.covered_ms == 4000
    red, held_1, held_2 = (_color_at(sampling, ms) for ms in (0, 1000, 2000))
    assert (red[0] > 200, red[1] < 80, red[2] < 80) == (True, True, True)
    # A frame held for a second is the sample of each instant it stays on screen.
    for green in (held_1, held_2, _color_at(sampling, 3000)):
        assert (green[1] > 100, green[0] < 80, green[2] < 80) == (True, True, True)


@needs_ffmpeg
async def test_real_ffmpeg_stops_at_the_count_cap(two_color_clip: Path) -> None:
    settings = _settings(video_keyframe_interval_ms=500, video_keyframe_max_count=3)

    sampling = await sample_frames(two_color_clip, duration_ms=3000, settings=settings)

    assert [frame.ms for frame in sampling.frames] == [0, 500, 1000]
    assert sampling.truncated
    assert sampling.skipped_count == 4


@needs_ffmpeg
@pytest.mark.parametrize(
    ("long_edge", "size"), [(1920, (320, 240)), (160, (160, 120))], ids=["not enlarged", "shrunk"]
)
async def test_real_ffmpeg_only_ever_shrinks_the_frame(
    two_color_clip: Path, long_edge: int, size: tuple[int, int]
) -> None:
    settings = _settings(
        upload_video_max_long_edge=long_edge, upload_video_max_short_edge=min(long_edge, 1080)
    )

    sampling = await sample_frames(two_color_clip, duration_ms=3000, settings=settings)

    picture = Image.open(BytesIO(sampling.frames[0].jpeg))
    assert picture.format == "JPEG"
    assert picture.size == size
