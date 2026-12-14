"""Keyframe sampling (NRC-9): the pictures a video's on-screen text is read from.

One frame is taken every VIDEO_KEYFRAME_INTERVAL_MS from 0, at most VIDEO_KEYFRAME_MAX_COUNT, and
never at an instant past the clip's end. The frames come from one ffmpeg child process, run by the
same runner as the upload probe (app.services.video_probe.run_limited): a timeout, a memory limit
and a kill when this task is cancelled. The clip is untrusted, so ffmpeg only opens the local file
and runs in a child, never in a thread. Frames go to a private temp directory that is always
removed; only their bytes are returned.
"""

import asyncio
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.config import Settings
from app.core.errors import VideoFrameError, VideoToolUnavailableError
from app.services.media import MediaRejectedError
from app.services.video_probe import (
    DECODE_THREADS,
    MAX_PROBE_OUTPUT_BYTES,
    VideoProbeTimeoutError,
    VideoProbeUnavailableError,
    run_limited,
)

# A frame must fit the providers that read it: a Converse image block takes 3.75 MB and a
# synchronous Textract call 10 MB, so 3.5 MB keeps a margin under the smaller. A fixed limit of
# theirs, not a setting.
MAX_FRAME_BYTES: Final = 3_500_000
# How much longer than its picture a container may be before the difference counts as unexamined:
# audio padding is a few tens of ms. shortcut: a fixed bound, not the video stream's own duration
# (the upload records only the container's); record that at upload and compare when it matters.
MAX_CONTAINER_PADDING_MS: Final = 250
# ffmpeg's -q:v for JPEG (2 best, 31 worst): about quality 90, sharp enough for small print.
JPEG_QSCALE: Final = 4
_FRAME_PATTERN: Final = "frame_%04d.jpg"
_FRAME_GLOB: Final = "frame_*.jpg"
_MS_PER_SECOND: Final = 1000


@dataclass(frozen=True, slots=True)
class SampledFrame:
    # ms is the instant that was asked for (k x interval), the time its OCR text is reported at.
    ms: int
    jpeg: bytes


@dataclass(frozen=True, slots=True)
class Sampling:
    frames: tuple[SampledFrame, ...]
    # How much of the clip the frames stand for: each covers one interval from its instant.
    covered_ms: int
    # Instants inside the clip that were not sampled because of VIDEO_KEYFRAME_MAX_COUNT.
    skipped_count: int

    @property
    def truncated(self) -> bool:
        return self.skipped_count > 0


@asynccontextmanager
async def _workdir() -> AsyncIterator[Path]:
    # A private directory (mode 0700), removed however sampling ends.
    directory = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="frames-"))
    try:
        yield directory
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


def _video_filter(interval_ms: int, long_edge: int) -> str:
    # fps keeps one frame per instant from 0 (start_time=0 repeats the first frame if the stream
    # starts a little late). round=up gives each frame to the first instant at or after its own
    # time, and the latest frame wins an instant, so the frame sampled at an instant is the one on
    # screen then. The clip's own timebase is kept: nothing is re-timed or stretched, so a
    # variable-frame-rate clip (a phone or screen recording) is sampled at the original instants
    # and a frame held for seconds is the sample for each instant it stays on screen. ffmpeg turns
    # a rotated phone clip upright before this filter, so the text is read the way a viewer sees
    # it. The picture is only ever shrunk, to the upload limit's long edge, keeping its shape.
    return (
        f"fps=fps={_MS_PER_SECOND}/{interval_ms}:start_time=0:round=up,"
        f"scale=w='min(iw,{long_edge})':h='min(ih,{long_edge})':force_original_aspect_ratio=decrease"
    )


def _command(path: Path, directory: Path, count: int, settings: Settings) -> list[str]:
    return [
        settings.video_decode_binary,
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-threads",
        str(DECODE_THREADS),
        "-i",
        f"file:{path}",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        _video_filter(settings.video_keyframe_interval_ms, settings.upload_video_max_long_edge),
        "-frames:v",
        str(count),
        "-q:v",
        str(JPEG_QSCALE),
        str(directory / _FRAME_PATTERN),
    ]


async def _extract(path: Path, directory: Path, count: int, settings: Settings) -> None:
    try:
        await run_limited(
            _command(path, directory, count, settings),
            # The same bound as the decode check: it also reads the whole clip once.
            timeout_seconds=settings.video_decode_timeout_seconds,
            max_output=MAX_PROBE_OUTPUT_BYTES,
            memory_bytes=settings.video_tool_memory_bytes,
        )
    except VideoProbeTimeoutError:
        raise VideoToolUnavailableError("Taking frames from the video timed out.") from None
    except VideoProbeUnavailableError:
        raise VideoToolUnavailableError() from None
    except MediaRejectedError:
        # The clip passed the upload checks, so the same file fails again: not retryable.
        raise VideoFrameError("Frames could not be taken from the video.") from None


def _read_frames(directory: Path, interval_ms: int) -> list[SampledFrame]:
    # Names are zero-padded, so name order is time order; the k-th file is the k-th instant.
    frames: list[SampledFrame] = []
    for index, file in enumerate(sorted(directory.glob(_FRAME_GLOB))):
        if file.stat().st_size > MAX_FRAME_BYTES:
            raise VideoFrameError(f"A video frame is over {MAX_FRAME_BYTES} bytes.")
        frames.append(SampledFrame(ms=index * interval_ms, jpeg=file.read_bytes()))
    return frames


async def sample_frames(path: Path, *, duration_ms: int, settings: Settings) -> Sampling:
    """Take the frames at 0, interval, 2 x interval ... up to the clip's end or the count cap.

    duration_ms is the clip's length as recorded at upload. An instant exactly at the end counts
    as inside the clip; if the tool has no frame there, the sampling simply ends one earlier.

    Raises:
        VideoFrameError: no frames could be taken, or a frame is over MAX_FRAME_BYTES.
        VideoToolUnavailableError: ffmpeg could not start or ran past its timeout (retryable).
    """
    if duration_ms <= 0:
        raise VideoFrameError("The video has no length to sample.")
    interval = settings.video_keyframe_interval_ms
    inside = duration_ms // interval + 1
    count = min(inside, settings.video_keyframe_max_count)
    async with _workdir() as directory:
        await _extract(path, directory, count, settings)
        # Reading the files is plain file work in one thread; the process itself ran above.
        frames = await asyncio.to_thread(_read_frames, directory, interval)
    if not frames:
        raise VideoFrameError("No frames could be taken from the video.")
    covered = min(duration_ms, len(frames) * interval)
    skipped = inside - count
    if skipped == 0 and duration_ms - covered < min(interval, MAX_CONTAINER_PADDING_MS):
        # The container is a little longer than its picture (AAC padding makes the audio a few tens
        # of ms longer in most MP4s), so the tool had no frame for the last instant. Only that
        # small a difference is tolerated: a larger one may be a picture that stops early or fails
        # to decode, and stays unexamined.
        covered = duration_ms
    return Sampling(frames=tuple(frames), covered_ms=covered, skipped_count=skipped)
