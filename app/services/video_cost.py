"""The go-live cost cap of a video validation (NRC-9): an estimate made before any paid call.

Pure: the job gives it the video model's own estimate and the clip's facts, and compares the
result with VIDEO_MAX_COST_USD_PER_MINUTE. Three services bill a video: the video model (priced by
its adapter), Textract on every sampled frame, and Transcribe on the sound.
"""

import math
from decimal import Decimal
from typing import Final

from app.core.config import Settings
from app.core.errors import VideoCostAboveLimitError
from app.services.providers.video import TRANSCRIBE_MAX_RESTARTS

_MS_PER_SECOND: Final = 1000
_MS_PER_MINUTE: Final = 60_000
# Transcribe bills each job for at least this many seconds.
TRANSCRIBE_MIN_BILLED_SECONDS: Final = 15
# The transcription, and the language check when the words are not sure (video_language.py); a
# FAILED language job is started again under a new name up to TRANSCRIBE_MAX_RESTARTS times.
TRANSCRIBE_JOBS_PER_VIDEO: Final = 1 + (1 + TRANSCRIBE_MAX_RESTARTS)


def estimated_cost_usd_per_minute(
    *, model_cost_usd: Decimal, duration_ms: int, has_audio: bool, settings: Settings
) -> Decimal:
    """What the whole check of one video would cost, per minute of video.

    The frames counted are the most the sampler takes (one per interval, capped), each one a
    Textract page. A clip under a minute is divided by a whole minute, so a short clip is not
    charged more per minute than its real price (the minimum billed seconds and rounding would
    otherwise push it over).
    """
    frames = min(
        duration_ms // settings.video_keyframe_interval_ms + 1, settings.video_keyframe_max_count
    )
    total = model_cost_usd + frames * settings.video_textract_usd_per_page
    if has_audio:
        seconds = max(math.ceil(duration_ms / _MS_PER_SECOND), TRANSCRIBE_MIN_BILLED_SECONDS)
        # Worst case: the transcription, then a language job that is restarted until it gives up.
        total += TRANSCRIBE_JOBS_PER_VIDEO * seconds * settings.video_transcribe_usd_per_second
    minutes = Decimal(max(duration_ms, _MS_PER_MINUTE)) / _MS_PER_MINUTE
    return total / minutes


def refuse_above_cap(
    *, model_cost_usd: Decimal, duration_ms: int, has_audio: bool, settings: Settings
) -> None:
    """Raise VideoCostAboveLimitError when the estimate is above the cap (equal passes)."""
    per_minute = estimated_cost_usd_per_minute(
        model_cost_usd=model_cost_usd,
        duration_ms=duration_ms,
        has_audio=has_audio,
        settings=settings,
    )
    if per_minute > settings.video_max_cost_usd_per_minute:
        raise VideoCostAboveLimitError(
            details={"estimated_usd_per_minute": str(per_minute.quantize(Decimal("0.0001")))}
        )
