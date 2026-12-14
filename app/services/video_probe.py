"""Video inspection (NRC-3): what an uploaded video really is, from its bytes, not its name.

The file is untrusted, so the probe (ffprobe) runs as a child process under a timeout and is
killed when it runs out, never in a thread: a thread cannot be stopped and every retry would add
another. The probe opens only the local file (protocol whitelist), its output is capped and parsed
into small models, and every limit comes from settings.

The probe reads headers and the index. A clip inside every limit is then decoded once, to nowhere,
by a second child process under its own timeout, so damaged picture or sound data is refused here
(VIDEO_CORRUPT) and not by the later step that extracts frames. Both children have an
address-space limit on a POSIX worker.
"""

import asyncio
import logging
import math
import os
import re
from asyncio.subprocess import DEVNULL, PIPE
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, ValidationError

from app.core.config import Settings
from app.models.enums import UploadReasonCode
from app.services.media import MediaRejectedError

logger = logging.getLogger(__name__)

INSPECTOR_NAME: Final = "ffprobe"
# Major brands of an ISO base media file the way MP4 uses it. A QuickTime file ("qt  ") shares
# the container code but is a different format.
MP4_BRANDS: Final = frozenset(
    {"isom", "iso2", "iso4", "iso5", "iso6", "mp41", "mp42", "avc1", "dash", "msdh", "M4V "}
)
# The one container the probe accepts, as ffprobe names it and as assets.container stores it.
VIDEO_CONTAINER: Final = "mp4"
ALLOWED_VIDEO_CODECS: Final = frozenset({"h264"})
ALLOWED_AUDIO_CODECS: Final = frozenset({"aac", "mp3"})
# Decoder threads for the decode check: enough to finish a clip well inside its timeout, few
# enough that a worker pod with several uploads in flight is not starved.
DECODE_THREADS: Final = 2
# A real clip has a video stream, maybe an audio stream and a few data tracks.
MAX_STREAMS: Final = 8
# ffprobe's JSON for a clip is a few KiB; anything near this is not a normal file.
MAX_PROBE_OUTPUT_BYTES: Final = 262_144
# The container's and the stream's duration may differ by this much (seconds) or by the fraction.
DURATION_TOLERANCE_SECONDS: Final = Decimal(1)
DURATION_TOLERANCE_FRACTION: Final = Decimal("0.05")
_FTYP_HEADER_BYTES: Final = 12
_FRAME_RATE_PLACES: Final = Decimal("0.001")
PROBE_UNAVAILABLE: Final = "The video probe is not available"
PROBE_TIMED_OUT: Final = "The video probe timed out"
_VERSION_PATTERN: Final = re.compile(r"^\S+ version (\S{1,60})")
# Only what a child needs to start; nothing from the worker's environment (credentials) reaches it.
_CHILD_ENV_KEYS: Final = ("PATH", "SYSTEMROOT")
# sh -c 'ulimit -v <KiB> && shift && exec "$@"': the first argument is the limit, the rest the tool.
_ULIMIT_SCRIPT: Final = 'ulimit -v "$1" && shift && exec "$@"'
# The exit codes of a POSIX shell that could not run a command (not found, not executable).
_SHELL_CANNOT_RUN: Final = frozenset({126, 127})


class VideoProbeUnavailableError(Exception):
    # The probe tool is missing or could not run; retryable, like a scanner outage.
    pass


class VideoProbeTimeoutError(Exception):
    # The probe ran past its timeout and was killed; counts as a failed attempt.
    pass


class VideoDecodeTimeoutError(VideoProbeUnavailableError):
    # The decode check ran past its timeout. The clip is inside every limit, so the work is
    # bounded and a slow or busy pod is the likelier cause: retryable (until the retry window
    # ends), not a failed attempt like a header probe that never finishes.
    pass


@dataclass(frozen=True, slots=True)
class VideoInfo:
    mime_type: str
    container: str
    video_codec: str
    audio_codec: str | None
    has_audio: bool
    duration_ms: int
    frame_rate: Decimal
    width_px: int
    height_px: int
    inspector: str
    inspector_version: str


class _Tags(BaseModel):
    model_config = ConfigDict(extra="ignore")
    major_brand: str | None = None


class _Format(BaseModel):
    model_config = ConfigDict(extra="ignore")
    format_name: str
    duration: str | None = None
    tags: _Tags | None = None


class _SideData(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # ffprobe 5 and later: the display matrix's rotation in degrees.
    rotation: float | None = None


class _StreamTags(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # Older ffprobe and some writers: rotation as a tag.
    rotate: str | None = None


class _Stream(BaseModel):
    model_config = ConfigDict(extra="ignore")
    codec_type: str | None = None
    side_data_list: list[_SideData] | None = None
    tags: _StreamTags | None = None
    codec_name: str | None = None
    width: int | None = None
    height: int | None = None
    r_frame_rate: str | None = None
    avg_frame_rate: str | None = None
    duration: str | None = None


class _Probe(BaseModel):
    model_config = ConfigDict(extra="ignore")
    format: _Format
    streams: list[_Stream]


def _corrupt() -> MediaRejectedError:
    return MediaRejectedError("VIDEO_CORRUPT", "The file is not a valid, complete video")


def check_signature(path: Path) -> None:
    """Refuse a file that is not an MP4 before any parser sees it.

    Raises:
        MediaRejectedError: empty file (MEDIA_EMPTY) or not an MP4 (VIDEO_UNSUPPORTED_CONTAINER).
    """
    with path.open("rb") as handle:
        header = handle.read(_FTYP_HEADER_BYTES)
    if not header:
        raise MediaRejectedError("MEDIA_EMPTY", "The file is empty")
    brand = header[8:12].decode("latin-1")
    if len(header) < _FTYP_HEADER_BYTES or header[4:8] != b"ftyp" or brand not in MP4_BRANDS:
        raise MediaRejectedError(
            "VIDEO_UNSUPPORTED_CONTAINER", "This video format is not supported"
        )


def _child_env() -> dict[str, str]:
    return {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}


def _with_memory_limit(argv: list[str], memory_bytes: int | None) -> list[str]:
    # A POSIX worker starts the tool through the shell's `ulimit -v` and `exec`, so the limit
    # binds the tool itself and no argument is ever parsed as shell text (they are "$@").
    # Windows (local development) has no such limit; the pod's limit is the bound there.
    if memory_bytes is None or os.name != "posix":
        return argv
    return ["/bin/sh", "-c", _ULIMIT_SCRIPT, "sh", str(memory_bytes // 1024), *argv]


async def run_limited(
    argv: list[str],
    *,
    timeout_seconds: float,
    max_output: int,
    memory_bytes: int | None = None,
) -> bytes:
    """Run argv (no shell) and return its stdout, killing it at the timeout or the output cap.

    With memory_bytes the child's address space is limited (POSIX): a tool that needs more fails
    like any other crash.

    Raises:
        VideoProbeUnavailableError: the program could not be started.
        VideoProbeTimeoutError: it ran past the timeout.
        MediaRejectedError: VIDEO_CORRUPT, it exited with an error or wrote more than max_output.
    """
    limited = _with_memory_limit(argv, memory_bytes)
    try:
        proc = await asyncio.create_subprocess_exec(
            *limited, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL, env=_child_env()
        )
    except OSError:
        # No arguments are logged: they hold the temp file's path, which is not a secret but is
        # of no use in a log.
        logger.exception("video probe could not start")
        raise VideoProbeUnavailableError(PROBE_UNAVAILABLE) from None
    assert proc.stdout is not None  # PIPE was requested  # noqa: S101
    output = bytearray()
    try:
        async with asyncio.timeout(timeout_seconds):
            while chunk := await proc.stdout.read(65_536):
                output += chunk
                if len(output) > max_output:
                    raise _corrupt()
            code = await proc.wait()
    except TimeoutError:
        raise VideoProbeTimeoutError(PROBE_TIMED_OUT) from None
    finally:
        if proc.returncode is None:
            proc.kill()
        # Reaped, and the pipe drained and closed, even when this task is being cancelled.
        await asyncio.shield(proc.communicate())
    if limited is not argv and code in _SHELL_CANNOT_RUN:
        # The shell could not start the tool (missing or not executable): not the file's fault.
        raise VideoProbeUnavailableError(PROBE_UNAVAILABLE)
    if code != 0:
        raise _corrupt()
    return bytes(output)


async def probe_version(
    binary: str, *, timeout_seconds: float, memory_bytes: int | None = None
) -> str:
    """A tool's version (the probe's is recorded with every result). Call when the worker starts.

    Raises:
        VideoProbeUnavailableError: the tool is missing or did not answer sensibly.
    """
    try:
        out = await run_limited(
            [binary, "-version"],
            timeout_seconds=timeout_seconds,
            max_output=MAX_PROBE_OUTPUT_BYTES,
            memory_bytes=memory_bytes,
        )
    except VideoProbeTimeoutError, MediaRejectedError:
        raise VideoProbeUnavailableError(PROBE_UNAVAILABLE) from None
    match = _VERSION_PATTERN.match(out.decode("utf-8", "replace"))
    if match is None:
        raise VideoProbeUnavailableError(PROBE_UNAVAILABLE)
    return match.group(1)


def _seconds(value: str | None) -> Decimal | None:
    # ffprobe prints durations as decimal strings ("12.345000") or "N/A".
    if value is None:
        return None
    try:
        seconds = Decimal(value)
    except ArithmeticError:
        return None
    return seconds if seconds.is_finite() and seconds >= 0 else None


def _frame_rate(value: str | None) -> Decimal:
    # "30000/1001" as a fraction of two integers; anything else is not a usable rate.
    match = re.fullmatch(r"(\d{1,9})/(\d{1,9})", value or "")
    if match is None or int(match.group(2)) == 0:
        raise _corrupt()
    rate = Decimal(int(match.group(1))) / Decimal(int(match.group(2)))
    return rate.quantize(_FRAME_RATE_PLACES, rounding=ROUND_HALF_UP)


def _stream_frame_rate(video: _Stream) -> Decimal:
    # The average rate is what a viewer sees. r_frame_rate is the least common multiple of every
    # rate in the stream: for a variable-rate phone or screen recording it can be several times
    # the real rate, so it is only the fallback when there is no average ("0/0").
    average = video.avg_frame_rate
    if average is not None and average != "0/0":
        rate = _frame_rate(average)
        if rate > 0:
            return rate
    return _frame_rate(video.r_frame_rate)


def _parse(output: bytes) -> _Probe:
    try:
        return _Probe.model_validate_json(output)
    except ValidationError:
        raise _corrupt() from None


def _single_video(streams: list[_Stream]) -> _Stream:
    video = [stream for stream in streams if stream.codec_type == "video"]
    if not video:
        raise _corrupt()
    if len(video) > 1:
        raise MediaRejectedError(
            "VIDEO_UNSUPPORTED_CONTAINER",
            "Videos with more than one picture track are not supported",
        )
    return video[0]


def _single_audio(streams: list[_Stream]) -> _Stream | None:
    # One audio track keeps the recorded codec and the decoded track the same; a second
    # track of any codec is refused rather than guessed at.
    audio = [stream for stream in streams if stream.codec_type == "audio"]
    if len(audio) > 1:
        raise MediaRejectedError(
            "VIDEO_UNSUPPORTED_CONTAINER",
            "Videos with more than one audio track are not supported",
        )
    return audio[0] if audio else None


def _quarter_turns(video: _Stream) -> int:
    # How many quarter turns the player applies to the picture: phones record landscape and
    # mark the clip rotated. Only multiples of 90 degrees are meaningful.
    angle: float | None = None
    for data in video.side_data_list or []:
        if data.rotation is not None:
            angle = data.rotation
            break
    if angle is None and video.tags is not None and video.tags.rotate is not None:
        try:
            angle = float(video.tags.rotate)
        except ValueError:
            raise _corrupt() from None
    if angle is None:
        return 0
    if not math.isfinite(angle) or abs(angle - round(angle)) > 0.01 or round(angle) % 90 != 0:
        raise _corrupt()
    return (round(angle) // 90) % 4


def _displayed_size(video: _Stream, settings: Settings) -> tuple[int, int]:
    # Width and height as the viewer sees them, checked against the long and short edge limits.
    width, height = video.width, video.height
    if width is None or height is None or width <= 0 or height <= 0:
        raise _corrupt()
    if _quarter_turns(video) % 2 == 1:
        width, height = height, width
    if (
        max(width, height) > settings.upload_video_max_long_edge
        or min(width, height) > settings.upload_video_max_short_edge
    ):
        raise MediaRejectedError("MEDIA_TOO_LARGE", "The video resolution is above the limit")
    return width, height


def _duration_ms(probe: _Probe, video: _Stream, settings: Settings) -> tuple[int, Decimal]:
    container = _seconds(probe.format.duration)
    if container is None or container == 0:
        raise _corrupt()
    stream = _seconds(video.duration)
    if stream is not None:
        gap = abs(container - stream)
        if gap > max(DURATION_TOLERANCE_SECONDS, container * DURATION_TOLERANCE_FRACTION):
            raise _corrupt()
    duration_ms = int((container * 1000).to_integral_value(rounding=ROUND_HALF_UP))
    if duration_ms > settings.upload_video_max_seconds * 1000:
        raise MediaRejectedError("VIDEO_TOO_LONG", "The video is longer than the limit")
    return duration_ms, container


def stored_video_refusal(
    *,
    container: str | None,
    video_codec: str | None,
    audio_codec: str | None,
    duration_ms: int | None,
    settings: Settings,
) -> UploadReasonCode | None:
    """The first of today's limits a stored video's inspected fields break, or None.

    The same rules as evaluate, on what an upload recorded, for a later use of the file: the
    limits may have been lowered since. A missing field never passes.
    """
    if container != VIDEO_CONTAINER:
        return UploadReasonCode.VIDEO_UNSUPPORTED_CONTAINER
    if video_codec not in ALLOWED_VIDEO_CODECS or (
        audio_codec is not None and audio_codec not in ALLOWED_AUDIO_CODECS
    ):
        return UploadReasonCode.VIDEO_UNSUPPORTED_CODEC
    if duration_ms is None or duration_ms > settings.upload_video_max_seconds * 1000:
        return UploadReasonCode.VIDEO_TOO_LONG
    return None


def evaluate(output: bytes, settings: Settings, *, inspector_version: str) -> VideoInfo:
    """Turn ffprobe's JSON into VideoInfo, or refuse the file by a limit or a rule.

    Raises:
        MediaRejectedError: the code names the check that failed (an UploadReasonCode value).
    """
    probe = _parse(output)
    if VIDEO_CONTAINER not in probe.format.format_name.split(","):
        raise MediaRejectedError(
            "VIDEO_UNSUPPORTED_CONTAINER", "This video format is not supported"
        )
    if len(probe.streams) > MAX_STREAMS:
        raise MediaRejectedError("VIDEO_UNSUPPORTED_CONTAINER", "The video has too many tracks")
    video = _single_video(probe.streams)
    if video.codec_name not in ALLOWED_VIDEO_CODECS:
        raise MediaRejectedError("VIDEO_UNSUPPORTED_CODEC", "This video codec is not supported")
    audio = _single_audio(probe.streams)
    if audio is not None and audio.codec_name not in ALLOWED_AUDIO_CODECS:
        raise MediaRejectedError("VIDEO_UNSUPPORTED_CODEC", "This audio codec is not supported")
    width, height = _displayed_size(video, settings)
    duration_ms, seconds = _duration_ms(probe, video, settings)
    rate = _stream_frame_rate(video)
    if rate <= 0 or rate > settings.upload_video_max_fps:
        raise MediaRejectedError("VIDEO_TOO_MANY_FRAMES", "The frame rate is above the limit")
    if (
        not math.isfinite(float(seconds * rate))
        or seconds * rate > settings.upload_video_max_frames
    ):
        raise MediaRejectedError("VIDEO_TOO_MANY_FRAMES", "The video has too many frames")
    return VideoInfo(
        mime_type="video/mp4",
        container=VIDEO_CONTAINER,
        video_codec=str(video.codec_name),
        audio_codec=audio.codec_name if audio is not None else None,
        has_audio=audio is not None,
        duration_ms=duration_ms,
        frame_rate=rate,
        width_px=width,
        height_px=height,
        inspector=INSPECTOR_NAME,
        inspector_version=inspector_version,
    )


async def inspect_video(path: Path, settings: Settings, *, inspector_version: str) -> VideoInfo:
    """Check the signature, probe the file in a child process and apply the limits.

    Raises:
        MediaRejectedError: the file is refused (code = an UploadReasonCode value).
        VideoProbeUnavailableError: the probe could not run (retry later).
        VideoProbeTimeoutError: the probe was killed at VIDEO_INSPECT_TIMEOUT_SECONDS.
    """
    check_signature(path)
    output = await run_limited(
        [
            settings.video_probe_binary,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-i",
            f"file:{path}",
        ],
        timeout_seconds=settings.video_inspect_timeout_seconds,
        max_output=MAX_PROBE_OUTPUT_BYTES,
        memory_bytes=settings.video_tool_memory_bytes,
    )
    info = evaluate(output, settings, inspector_version=inspector_version)
    # Only a clip inside every limit is decoded, so the work is bounded by those limits.
    await check_decodes(path, settings)
    return info


async def check_decodes(path: Path, settings: Settings) -> None:
    """Decode the whole clip once, to nowhere, and refuse it if the decoder finds an error.

    The headers can be perfect while the picture or sound data is damaged; this is what finds it.
    -xerror makes the first decode error end the run with a failure status.

    Raises:
        MediaRejectedError: VIDEO_CORRUPT, the decoder reported an error.
        VideoProbeUnavailableError: the decoder could not run (retry later).
        VideoDecodeTimeoutError: the decoder was killed at VIDEO_DECODE_TIMEOUT_SECONDS (retry
            later; a subclass of VideoProbeUnavailableError).
    """
    try:
        await _decode(path, settings)
    except VideoProbeTimeoutError:
        raise VideoDecodeTimeoutError(PROBE_TIMED_OUT) from None


async def check_audio_decodes(path: Path, settings: Settings) -> None:
    """Decode the first audio track once, to nowhere: the sound can be taken out of the file.

    The video job runs it before it pays for a transcription. The file must have an audio track
    (a clip without one has nothing to decode and is refused like a damaged one).

    Raises:
        MediaRejectedError: VIDEO_CORRUPT, the decoder reported an error.
        VideoProbeUnavailableError: the decoder could not run, or ran past its timeout (retry
            later).
    """
    try:
        await _decode(path, settings, audio_only=True)
    except VideoProbeTimeoutError:
        raise VideoDecodeTimeoutError(PROBE_TIMED_OUT) from None


async def _decode(path: Path, settings: Settings, *, audio_only: bool = False) -> None:
    # audio_only: decode the first audio track and ignore the picture.
    only_audio = ["-vn", "-map", "0:a:0"] if audio_only else []
    await run_limited(
        [
            settings.video_decode_binary,
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "file",
            "-threads",
            str(DECODE_THREADS),
            "-i",
            f"file:{path}",
            *only_audio,
            "-f",
            "null",
            "-",
        ],
        timeout_seconds=settings.video_decode_timeout_seconds,
        max_output=MAX_PROBE_OUTPUT_BYTES,
        memory_bytes=settings.video_tool_memory_bytes,
    )
