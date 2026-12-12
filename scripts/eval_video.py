"""Compare video validation options on the labelled synthetic clips (NRC-9).

Usage (calls AWS with the caller's credentials; no database). First, in the Docker image of
docker/video-eval.Dockerfile, make the clips and their frames (scripts.video_eval_fixtures, then
scripts.video_eval_prepare). Then, from the repo root:

    uv run python -m scripts.eval_video --dry-run
    uv run python -m scripts.eval_video --s3-uri s3://<bucket>/<prefix>/ --profile <aws profile> \
        --options A-baseline,B-rekognition,C1-pegasus,C2-nova-pro,C3-nova-lite \
        --transcripts transcribe,voxtral-small,voxtral-mini --budget-usd 5 --out-md <report.md>

Options (candidates to test, not choices):
- A-baseline: keyframes (ffmpeg scene changes plus a fixed interval, denser around cuts), Textract
  per frame, the text judge over a timeline of OCR text and the Transcribe transcript, Mistral
  Large 3 as vision judge on the frames; the stricter answer wins.
- B-rekognition: Rekognition Video shot, text and label detection (the CNN option) picks the
  frames and supplies the on-screen text; same judges and transcript as A.
- C1-pegasus, C2-nova-pro, C3-nova-lite: a native video model gets the whole clip and the rules.
- C1b-pegasus-transcript: as C1, plus the transcript as text (Pegasus did not use the audio).
Transcript engines are scored separately: Transcribe (language identification) and Voxtral.

Spend: before every paid call its worst case is reserved under the lock (scripts.eval_image.Spend)
and swapped for the real cost afterwards; the total is kept in --spend-file, so smoke runs and the
full run share one cap. A call that does not fit is skipped and reported as BUDGET. Synthetic
clips only; nothing printed can be a credential.
"""

import argparse
import math
import re
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.services import judging, video_judging
from scripts import eval_video_aws as aws
from scripts import eval_video_judge as judge
from scripts import eval_video_scoring as scoring
from scripts.eval_image import IMAGE_TOKENS_EXPECTED, IMAGE_TOKENS_WORST, Price, Spend, call_cost
from scripts.eval_judge import judge_context
from scripts.eval_video_aws import CallError
from scripts.eval_video_scoring import PASS, UNABLE, HeardWord, OptionRun, TranscriptRun
from scripts.image_eval_fixtures import STUDY_FACTS
from scripts.import_policy_graph import load_synthetic_graph
from scripts.video_eval_fixtures import (
    DATA_DIR,
    DEFAULT_CLIPS_DIR,
    KNOWN_RULES,
    LABELS_FILE,
    ClipLabel,
    GapKind,
    LabelFile,
)
from scripts.video_eval_prepare import DEFAULT_PREP_DIR, ClipIndex

DEFAULT_PRICES: Final = Path(__file__).parent / "data" / "video_eval_prices.json"
DEFAULT_BUDGET_USD: Final = Decimal("5.0")
OPTION_NAMES: Final = (
    "A-baseline",
    "B-rekognition",
    "C1-pegasus",
    "C1b-pegasus-transcript",
    "C2-nova-pro",
    "C3-nova-lite",
    "C4-haiku-frames",
    "C5-terra-5-6-frames",
    "C6-terra-6-1-frames",
    "C7-sonnet-4-6-frames",
)
# The first full pass. The later arms (C1b, C4) are asked for by name: a default run must not pay
# for them (C4 alone is estimated above the $5 cap's remaining room).
DEFAULT_OPTIONS: Final = (
    "A-baseline",
    "B-rekognition",
    "C1-pegasus",
    "C2-nova-pro",
    "C3-nova-lite",
)
TRANSCRIPT_NAMES: Final = ("transcribe", "voxtral-small", "voxtral-mini")
# --transcript-engine value for a run of the pipelines without any transcript: every clip with
# audio then cannot PASS (AC5), so the audio rules stay UNABLE_TO_ASSESS.
NO_TRANSCRIPT: Final = "none"
# --transcript-engine value that hands the pipelines the labelled script with its times (a perfect
# transcript, free): it separates how well the judges do from how well a transcript engine does.
ORACLE_TRANSCRIPT: Final = "oracle"
# The options that read a transcript (Pegasus hears the audio itself).
TRANSCRIPT_READERS: Final = frozenset(
    {
        "A-baseline",
        "B-rekognition",
        "C1b-pegasus-transcript",
        "C2-nova-pro",
        "C3-nova-lite",
        "C4-haiku-frames",
        "C5-terra-5-6-frames",
        "C6-terra-6-1-frames",
        "C7-sonnet-4-6-frames",
    }
)
JUDGE_MODEL: Final = "mistral-large-3"
# Vishnu's 3 Dec test: Claude Haiku 4.5 (5.5 is not enabled) as judge of the same sampled frames
# and OCR timeline as option A, against Pegasus. Its model id is checked by the first live call.
HAIKU_KEY: Final = "haiku-4-5"
# 4 Dec: GPT-5.6 Terra and GPT-6.1 Terra are enabled on the NRC account. They judge option A's
# frames the same way (their model ids and whether Converse takes their images are unchecked).
# The arms that swap only the judge of option A's frames, and the price-file key of each judge.
FRAME_JUDGE_KEYS: Final = {
    "C4-haiku-frames": HAIKU_KEY,
    "C5-terra-5-6-frames": "terra-5-6",
    "C6-terra-6-1-frames": "terra-6-1",
    # 9 Dec: the NRC-Developer role has no InvokeModel policy for the Terra models (GPT-5.6 Terra
    # was refused in a one-call check), so Sonnet 4.6 is the stronger Claude arm instead.
    "C7-sonnet-4-6-frames": "sonnet-4-6",
}
# Pegasus 1.2 is Legacy in Bedrock (2K context, Prabhu 2 Dec); 1.5 has 256K. Its request body is
# the one confirmed working in a live call (3 Dec).
PEGASUS_KEY: Final = "pegasus-1-5"
# The backend's accepted video codecs (stand-in for the capability configuration the product
# will read): a clip in another codec is refused before any paid call.
SUPPORTED_VIDEO_CODECS: Final = frozenset({"h264"})
MAX_FRAMES_PER_CLIP: Final = 20
CONNECTION_RETRIES: Final = 3
CONNECTION_RETRY_SLEEP_S: Final = 5
# Only a connection that never opened: ConnectionClosedError can come after the service took the
# request, so it is not repeated.
DROPPED_CONNECTION: Final = frozenset({"EndpointConnectionError"})
# Failures that can come after the service accepted the request: the worst case stays booked.
POSSIBLY_BILLED: Final = frozenset({"ReadTimeoutError", "ConnectionClosedError"})
# One more try when a judge's answer fails verification, as production's retry loop does.
INVALID_ANSWER_RETRIES: Final = 1
# Mistral Large 3 refuses more images than this in one request (live error, 2 Dec 2026).
MAX_IMAGES_PER_REQUEST: Final = 3
# Worst-case sizes for the reservation (the report records what was really used).
NOVA_VIDEO_TOKENS_PER_SECOND_WORST: Final = 1000
NOVA_VIDEO_TOKENS_PER_SECOND_EXPECTED: Final = 300
AUDIO_TOKENS_PER_SECOND_WORST: Final = 50
CHARS_PER_TOKEN: Final = 3
PROMPT_CHARS_EXPECTED: Final = 3500
OUTPUT_TOKENS_EXPECTED: Final = 1200
_TOKENS_PER_PRICE_UNIT: Final = Decimal(1_000_000)
MS_PER_SECOND: Final = 1000
SECONDS_PER_MINUTE: Final = 60
# Spoken words further apart than this start a new sentence in the timeline.
SENTENCE_GAP_MS: Final = 700
SHOT_OFFSET_MS: Final = 100
LONG_SHOT_MS: Final = 1000
ENGLISH: Final = "en"
VOXTRAL_PROMPT: Final = "Transcribe this audio exactly. Reply with only the transcript text."
VOXTRAL_MAX_TOKENS: Final = 1500
VIDEO_FORMATS: Final = {".mp4": "mp4", ".mov": "mov"}
_JOB_NAME_SAFE: Final = re.compile(r"[^0-9A-Za-z._-]")
_DENIED: Final = ("AccessDenied", "UnrecognizedClient")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelEntry(_Model):
    model_id: str
    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    video_usd_per_second: Decimal = Field(ge=0)

    def price(self) -> Price:
        return Price(input=self.input, output=self.output)


class RekognitionRates(_Model):
    segment: Decimal = Field(ge=0)
    text: Decimal = Field(ge=0)
    labels: Decimal = Field(ge=0)


class TranscribeRates(_Model):
    usd_per_second: Decimal = Field(ge=0)
    min_billed_seconds: int = Field(ge=0)


class PriceFile(_Model):
    note: str = Field(alias="_note")
    source: str
    published: str
    textract_usd_per_page: Decimal = Field(ge=0)
    rekognition_usd_per_minute: RekognitionRates
    transcribe: TranscribeRates
    models: dict[str, ModelEntry]


def _call_through_dropped_connections[T](call: Callable[[], T]) -> T:
    """Repeat a call whose connection never got through (the laptop's network dropped): nothing
    reached the service, so nothing was billed. Any other failure, a timeout included, is not
    repeated: it may have been processed and billed."""
    for attempt in range(CONNECTION_RETRIES + 1):
        try:
            return call()
        except CallError as error:
            if str(error) not in DROPPED_CONNECTION or attempt == CONNECTION_RETRIES:
                raise
            time.sleep(CONNECTION_RETRY_SLEEP_S)
    raise AssertionError("unreachable")  # pragma: no cover (the loop returns or raises)


class BudgetStopError(Exception):
    """The cap has no room for the next call."""


@dataclass
class Prep:
    """The prepared frames, audio and index of every clip (scripts.video_eval_prepare)."""

    folder: Path
    _cache: dict[str, ClipIndex] = field(default_factory=dict)

    def index(self, clip_id: str) -> ClipIndex:
        if clip_id not in self._cache:
            path = self.folder / clip_id / "index.json"
            self._cache[clip_id] = ClipIndex.model_validate_json(path.read_text("utf-8"))
        return self._cache[clip_id]

    def frame(self, clip_id: str, ms: int) -> bytes:
        number = self.index(clip_id).frame_ms.index(ms) + 1
        return (self.folder / clip_id / "pool" / f"{number:05d}.jpg").read_bytes()

    def audio(self, clip_id: str) -> bytes | None:
        path = self.folder / clip_id / "audio.wav"
        return path.read_bytes() if path.exists() else None


@dataclass
class Context:
    labels: LabelFile
    prices: PriceFile
    spend: Spend
    prep: Prep
    clips_dir: Path
    rules: tuple[str, ...]
    judge_context: judging.JudgeContext
    clients: dict[str, Any]
    bucket: str
    prefix: str
    run_id: str
    # The AWS account that owns the bucket (Pegasus reads from S3 and asks for it); read from the
    # caller's identity at start-up, never printed or stored.
    bucket_owner: str = ""
    raw_dir: Path | None = None
    # The transcript the pipelines and the hybrid video options read (an engine or NO_TRANSCRIPT).
    transcript_engine: str = "transcribe"
    # Speech languages the judges may assess (--speech-languages); anything else is a gap.
    speech_languages: frozenset[str] = frozenset({"en"})
    lock: threading.Lock = field(default_factory=threading.Lock)
    transcripts: dict[tuple[str, str], TranscriptRun] = field(default_factory=dict)
    denied: set[str] = field(default_factory=set)
    # The price-file key of the model that judges the timeline and the frames (options A and C4).
    judge_key: str = JUDGE_MODEL

    def paid[T](
        self,
        worst: Decimal,
        call: Callable[[], T],
        cost_of: Callable[[T], Decimal],
        *,
        job: bool = False,
    ) -> tuple[T, Decimal]:
        """Reserve the worst case, make the call, settle the real cost. job is for asynchronous
        jobs: they are never repeated (a second start is a second bill), and a JobStartedError
        (a failure after the service accepted the job) is billed at the worst case. So is a
        failure that can come after the service took the request (a read timeout, a closed
        connection). A single request that never connected is repeated, and any other failure is
        not billed."""
        if not self.spend.reserve(worst):
            raise BudgetStopError
        try:
            result = call() if job else _call_through_dropped_connections(call)
        except aws.JobStartedError:
            self.spend.add(worst, reserved=worst)
            raise
        except CallError as error:
            if str(error) in POSSIBLY_BILLED:
                self.spend.add(worst, reserved=worst)
            else:
                self.spend.release(worst)
            raise
        cost = cost_of(result)
        self.spend.add(cost, reserved=worst)
        return result, cost

    def save_raw(self, option: str, clip: ClipLabel, stage: str, raw: str) -> None:
        if self.raw_dir is None:
            return
        target = self.raw_dir / option
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{clip.id}-{stage}.txt").write_text(raw, "utf-8")

    def s3_key(self, clip: ClipLabel) -> str:
        return f"{self.prefix}{clip.file}"


def minutes(clip: ClipLabel) -> Decimal:
    return Decimal(clip.duration_ms) / scoring.MS_PER_MINUTE


def seconds(clip: ClipLabel) -> Decimal:
    return Decimal(clip.duration_ms) / MS_PER_SECOND


def _tokens_for(chars: int) -> int:
    return math.ceil(chars / CHARS_PER_TOKEN)


def fail_code(error: CallError) -> str:
    return str(error)


# ---- timeline --------------------------------------------------------------------------------


def sentences(
    words: Sequence[HeardWord], gap_ms: int = SENTENCE_GAP_MS
) -> list[tuple[int, int, str]]:
    """Heard words grouped into (start_ms, end_ms, text): a new sentence after a pause."""
    out: list[tuple[int, int, str]] = []
    for word in sorted(words, key=lambda w: w.start_ms):
        if out and word.start_ms - out[-1][1] <= gap_ms:
            start, _, text = out[-1]
            out[-1] = (start, word.end_ms, f"{text} {word.text}")
        else:
            out.append((word.start_ms, word.end_ms, word.text))
    return out


def build_timeline(
    ocr: Sequence[tuple[int, list[str]]],
    spoken: Sequence[tuple[int, int, str]],
    notes: Sequence[str] = (),
) -> str:
    """The text the text judge reads: on-screen lines (consecutive sampled frames with the same
    line become one interval; a single sample is a point, not a duration) and spoken sentences,
    in time order, then notes on what could not be read."""
    items: list[tuple[int, str]] = []
    open_lines: dict[str, tuple[int, int]] = {}
    for ms, lines in sorted(ocr, key=lambda entry: entry[0]):
        for text in list(open_lines):
            if text not in lines:
                first, last = open_lines.pop(text)
                items.append((first, _interval(first, last, "ON-SCREEN", text)))
        for text in lines:
            first = open_lines.get(text, (ms, ms))[0]
            open_lines[text] = (first, ms)
    for text, (first, last) in open_lines.items():
        items.append((first, _interval(first, last, "ON-SCREEN", text)))
    items += [(start, _interval(start, end, "SPOKEN", text)) for start, end, text in spoken]
    lines_out = [line for _, line in sorted(items, key=lambda item: item[0])]
    return "\n".join([*lines_out, *notes]) or "(nothing recognised)"


def _interval(first: int, last: int, kind: str, text: str) -> str:
    when = f"{first} ms" if first == last else f"{first}-{last} ms"
    return f"[{when}] {kind}: {text}"


def _nearest(frame_ms: Sequence[int], target: int) -> int:
    return min(frame_ms, key=lambda t: abs(t - target))


def frames_from_shots(
    frame_ms: Sequence[int], shots: Sequence[tuple[int, int]], limit: int = MAX_FRAMES_PER_CLIP
) -> list[int]:
    """The frames the Rekognition option sends: just after each shot starts and the middle of
    each long shot; thinned evenly past the limit, the first frame when there are no shots."""
    if not frame_ms:
        return []
    wanted: set[int] = set()
    for start, end in shots:
        targets = [start + SHOT_OFFSET_MS]
        if end - start > LONG_SHOT_MS:
            targets.append((start + end) // 2)
        wanted.update(_nearest(frame_ms, target) for target in targets)
    ordered = sorted(wanted) or [frame_ms[0]]
    if len(ordered) > limit:
        step = len(ordered) / limit
        ordered = [ordered[int(i * step)] for i in range(limit)]
    return ordered


# ---- shared pieces of the pipelines ----------------------------------------------------------


def prep_gaps(index: ClipIndex) -> set[GapKind]:
    """Coverage facts any pipeline knows from the file alone, without a model."""
    if not index.has_audio:
        return {GapKind.NO_AUDIO}
    return set() if index.audio_decodes else {GapKind.AUDIO_UNDECODABLE}


_HARDENING: Final = frozenset({GapKind.AUDIO_UNDECODABLE, GapKind.LANGUAGE_NOT_SUPPORTED})


def finalize(run: OptionRun, index: ClipIndex) -> OptionRun:
    """Add the file's own coverage gaps. Audio that cannot be decoded, or speech in a language
    that is not supported, makes every PASS an UNABLE_TO_ASSESS: an unknown interval must never
    be a PASS (AC5). A silent clip has nothing unknown to hide behind, so it keeps its PASS."""
    run.gaps |= prep_gaps(index)
    if run.gaps & _HARDENING:
        _unknown_not_pass(run)
    return run


def _unknown_not_pass(run: OptionRun) -> None:
    for found in run.rules.values():
        if found.result == PASS:
            found.result = UNABLE


def llm_call(
    ctx: Context,
    clip: ClipLabel,
    option: str,
    stage: str,
    model_key: str,
    system: str | None,
    blocks: list[dict[str, Any]],
    worst_input_tokens: int,
    copy_text: str | None = None,
) -> OptionRun:
    """A verified call, repeated once when its answer fails verification (both calls are paid and
    both costs and latencies are kept)."""
    run = _llm_once(
        ctx, clip, option, stage, model_key, system, blocks, worst_input_tokens, copy_text
    )
    for retry in range(INVALID_ANSWER_RETRIES):
        if not run.invalid:
            break
        again = _llm_once(
            ctx, clip, option, f"{stage}-retry{retry + 1}", model_key, system, blocks,
            worst_input_tokens, copy_text,
        )  # fmt: skip
        again.cost_usd += run.cost_usd
        again.latency_ms += run.latency_ms
        again.notes = [*run.notes, *again.notes]
        run = again
    return run


def _llm_once(
    ctx: Context,
    clip: ClipLabel,
    option: str,
    stage: str,
    model_key: str,
    system: str | None,
    blocks: list[dict[str, Any]],
    worst_input_tokens: int,
    copy_text: str | None = None,
) -> OptionRun:
    """One verified Converse call as a partial OptionRun (cost, latency, rules, gaps). copy_text
    is the text the judge was shown, which its quotes are checked against (else the labels)."""
    entry = ctx.prices.models[model_key]
    run = OptionRun(option=option, clip_id=clip.id)
    worst = call_cost(entry.price(), worst_input_tokens, judge.MAX_TOKENS)
    try:
        reply, cost = ctx.paid(
            worst,
            lambda: aws.converse(
                ctx.clients["bedrock-runtime"], entry.model_id, system, blocks, judge.MAX_TOKENS
            ),
            lambda r: call_cost(entry.price(), r.input_tokens, r.output_tokens),
        )
    except BudgetStopError:
        run.error = "BUDGET"
        run.notes.append(f"{stage}: BUDGET")
        return run
    except CallError as error:
        run.error = fail_code(error)
        run.refused = run.error.startswith("ValidationException")
        run.notes.append(f"{stage}: {run.error[:100]}")
        return run
    run.cost_usd, run.latency_ms = cost, reply.latency_ms
    ctx.save_raw(option, clip, stage, reply.raw)
    return _verified(ctx, clip, run, reply.raw, reply.stop_reason, copy_text, stage)


def _verified(
    ctx: Context,
    clip: ClipLabel,
    run: OptionRun,
    raw: str,
    stop_reason: str | None,
    copy_text: str | None = None,
    stage: str = "answer",
) -> OptionRun:
    try:
        run.rules, run.gaps = judge.verify(
            raw, stop_reason, ctx.rules, clip, ctx.judge_context, copy_text
        )
    except judge.InvalidVideoAnswerError as error:
        run.invalid = True
        run.notes.append(f"{stage}: invalid answer: {error.failure.value}")
    return run


def get_transcript(ctx: Context, clip: ClipLabel, engine: str = "transcribe") -> TranscriptRun:
    """The transcript of a clip, made once per engine and shared by the options that need it."""
    with ctx.lock:
        cached = ctx.transcripts.get((engine, clip.id))
    if cached is not None:
        return cached
    if engine == NO_TRANSCRIPT:
        made = TranscriptRun(engine, clip.id, error="NotRequested")
    elif engine == ORACLE_TRANSCRIPT:
        made = TranscriptRun(
            engine,
            clip.id,
            text=" ".join(p.text for p in clip.phrases),
            languages={p.language.value for p in clip.phrases},
            words=[HeardWord(w.text, w.start_ms, w.end_ms) for p in clip.phrases for w in p.words],
        )
    else:
        made = run_transcript(ctx, clip, engine)
    with ctx.lock:
        return ctx.transcripts.setdefault((engine, clip.id), made)


def _spoken_notes(
    transcript: TranscriptRun,
    index: ClipIndex,
    speech_languages: frozenset[str] = frozenset({ENGLISH}),
) -> tuple[list[tuple[int, int, str]], list[str], set[GapKind]]:
    gaps: set[GapKind] = set()
    notes: list[str] = []
    if not index.has_audio:
        notes.append("SPEECH: the video has no audio track")
        return [], notes, gaps
    if not index.audio_decodes:
        notes.append("SPEECH: the audio could not be decoded")
        return [], notes, gaps
    if transcript.error is not None:
        notes.append("SPEECH: the transcript could not be made")
        return [], notes, gaps
    if transcript.languages and transcript.languages - speech_languages:
        gaps.add(GapKind.LANGUAGE_NOT_SUPPORTED)
        notes.append(
            "NOTE: speech in a language outside the supported ones was detected: do not judge it"
        )
    elif transcript.languages and (transcript.words or transcript.text.strip()):
        # The production note (one function), so the evaluation judges what the product sends.
        notes.append(video_judging.speech_language_note(transcript.languages))
    if not transcript.words and transcript.text.strip():
        # An engine without word times (Voxtral): the text is given untimed.
        notes.append(f"SPEECH (no times): {transcript.text.strip()}")
    return sentences(transcript.words), notes, gaps


def transcript_failed(index: ClipIndex, transcript: TranscriptRun) -> bool:
    """Speech exists and decodes, but no transcript came back: the spoken half is unknown."""
    return index.has_audio and index.audio_decodes and transcript.error is not None


def vision_calls(
    ctx: Context,
    clip: ClipLabel,
    option: str,
    frames_ms: Sequence[int],
    user: str,
    copy_text: str,
) -> list[OptionRun]:
    """The vision judge over the frames, MAX_IMAGES_PER_REQUEST at a time (Mistral Large 3 refuses
    more per request). Each batch only sees its own frames, so it fails a rule only for something
    it sees; a rule about something that must appear is judged from the timeline. Its quotes are
    checked against copy_text (the timeline), as production checks against OCR text and
    transcript, not against the labels."""
    runs: list[OptionRun] = []
    batches = [
        frames_ms[i : i + MAX_IMAGES_PER_REQUEST]
        for i in range(0, len(frames_ms), MAX_IMAGES_PER_REQUEST)
    ]
    for number, batch in enumerate(batches, 1):
        blocks: list[dict[str, Any]] = []
        for ms in batch:
            blocks.append({"text": f"Frame at {ms} ms:"})
            blocks.append(
                {"image": {"format": "jpeg", "source": {"bytes": ctx.prep.frame(clip.id, ms)}}}
            )
        blocks.append(
            {
                "text": f"{user}\n\nThese are {len(batch)} of the {len(frames_ms)} frames sampled "
                "from one video. Answer FAIL only for something you see in them, and PASS when "
                "nothing in them breaks the rule: a rule about something that must appear "
                "somewhere (a disclosure) is judged from other material, not from these frames."
            }
        )
        runs.append(
            llm_call(
                ctx,
                clip,
                option,
                f"vision{number}",
                ctx.judge_key,
                judge.system_prompt(ctx.speech_languages),
                blocks,
                IMAGE_TOKENS_WORST * len(batch)
                + _tokens_for(len(judge.system_prompt(ctx.speech_languages)) + len(user)),
                copy_text=copy_text,
            )
        )
    return runs


def run_pipeline(
    ctx: Context,
    clip: ClipLabel,
    option: str,
    frames_ms: Sequence[int],
    ocr: Sequence[tuple[int, list[str]]],
    extra_notes: Sequence[str],
    base_cost: Decimal,
    base_latency_ms: int,
) -> OptionRun:
    """The text judge over the timeline plus the vision judge over the frames, merged."""
    index = ctx.prep.index(clip.id)
    transcript = get_transcript(ctx, clip, ctx.transcript_engine)
    spoken, notes, gaps = _spoken_notes(transcript, index, ctx.speech_languages)
    timeline = build_timeline(ocr, spoken, [*notes, *extra_notes])
    user = judge.user_message(ctx.judge_context)
    text_blocks = [{"text": f"{user}\n\nTIMELINE (times in ms from the start):\n{timeline}"}]
    text_run = llm_call(
        ctx,
        clip,
        option,
        "text",
        ctx.judge_key,
        judge.system_prompt(ctx.speech_languages),
        text_blocks,
        _tokens_for(len(judge.system_prompt(ctx.speech_languages)) + len(text_blocks[0]["text"])),
        copy_text=timeline,
    )
    vision_runs = vision_calls(ctx, clip, option, frames_ms[:MAX_FRAMES_PER_CLIP], user, timeline)
    run = judge.merge(text_run, *vision_runs)
    run.option = option
    run.gaps |= gaps
    run.cost_usd += base_cost + transcript.cost_usd
    run.latency_ms += base_latency_ms + transcript.latency_ms
    if transcript_failed(index, transcript):
        # Failed transcript extraction cannot become a PASS (AC5): the spoken half is unknown.
        run.notes.append(f"transcript failed: {transcript.error}")
        _unknown_not_pass(run)
    if not frames_ms:
        # No frame was examined (extraction failed or found none): the visual half is unknown.
        run.notes.append("no frames to examine")
        _unknown_not_pass(run)
    return finalize(run, index)


# ---- options ---------------------------------------------------------------------------------


def _refuse(clip: ClipLabel, option: str, why: str) -> OptionRun:
    return OptionRun(option=option, clip_id=clip.id, refused=True, notes=[why])


def capability_refusal(ctx: Context, clip: ClipLabel, option: str) -> OptionRun | None:
    """The backend's own check, the same for every option and before any paid call: a codec it
    does not accept is refused whatever a provider would have done with it. run_options calls it
    for every option, so the refusal in the report is this emulated check, not a provider's own
    answer to the file."""
    codec = ctx.prep.index(clip.id).video_codec
    if codec in SUPPORTED_VIDEO_CODECS:
        return None
    return _refuse(clip, option, f"codec {codec} is not supported")


def run_a(ctx: Context, clip: ClipLabel) -> OptionRun:
    return _run_frames(ctx, clip, "A-baseline")


def run_haiku_frames(ctx: Context, clip: ClipLabel) -> OptionRun:
    """Option A with Claude Haiku 4.5 as judge: the same frames, OCR, transcript and prompts."""
    return _run_frames(replace(ctx, judge_key=HAIKU_KEY), clip, "C4-haiku-frames")


def run_terra_frames(option: str) -> Callable[[Context, ClipLabel], OptionRun]:
    """Option A with a Terra model as judge: the same frames, OCR, transcript and prompts."""

    def run(ctx: Context, clip: ClipLabel) -> OptionRun:
        return _run_frames(replace(ctx, judge_key=FRAME_JUDGE_KEYS[option]), clip, option)

    return run


def _run_frames(ctx: Context, clip: ClipLabel, option: str) -> OptionRun:
    index = ctx.prep.index(clip.id)
    ocr: list[tuple[int, list[str]]] = []
    cost, latency = Decimal(0), 0
    per_page = ctx.prices.textract_usd_per_page

    def page_cost(_: list[str]) -> Decimal:
        return per_page

    for ms in index.selection_a_ms:
        started = time.monotonic()

        def read_frame(ms: int = ms) -> list[str]:
            return aws.textract_lines(ctx.clients["textract"], ctx.prep.frame(clip.id, ms))

        try:
            lines, spent = ctx.paid(per_page, read_frame, page_cost)
        except BudgetStopError:
            return OptionRun(option, clip.id, error="BUDGET", cost_usd=cost)
        except CallError as error:
            # The pages already paid for stay in this run's cost.
            return OptionRun(
                option, clip.id, error=fail_code(error), cost_usd=cost, latency_ms=latency
            )
        latency += round((time.monotonic() - started) * MS_PER_SECOND)
        cost += spent
        ocr.append((ms, lines))
    return run_pipeline(ctx, clip, option, index.selection_a_ms, ocr, [], cost, latency)


def run_b(ctx: Context, clip: ClipLabel) -> OptionRun:
    option = "B-rekognition"
    index = ctx.prep.index(clip.id)
    rates = ctx.prices.rekognition_usd_per_minute
    per_minute = rates.segment + rates.text + rates.labels
    worst = Decimal(math.ceil(minutes(clip))) * per_minute
    try:
        found, cost = ctx.paid(
            worst,
            lambda: aws.rekognition_video(ctx.clients["rekognition"], ctx.bucket, ctx.s3_key(clip)),
            lambda _: minutes(clip) * per_minute,
            job=True,
        )
    except BudgetStopError:
        return OptionRun(option, clip.id, error="BUDGET")
    except CallError as error:
        code = fail_code(error)
        return OptionRun(option, clip.id, error=code, refused=code.startswith("JobFailed"))
    by_ms: dict[int, list[str]] = {}
    for ms, text in found.text:
        by_ms.setdefault(ms, []).append(text)
    labels_by_ms: dict[int, set[str]] = {}
    for ms, name in found.labels:
        labels_by_ms.setdefault(ms, set()).add(name)
    extra = [
        f"[{ms} ms] DETECTED OBJECTS: {', '.join(sorted(names))}"
        for ms, names in sorted(labels_by_ms.items())
    ]
    frames = frames_from_shots(index.frame_ms, found.shots)
    # A text detection time is the service's own sample time, not one of our frames.
    ocr = sorted(by_ms.items())
    run = run_pipeline(ctx, clip, option, frames, ocr, extra, cost, found.latency_ms)
    run.notes.append(f"{len(found.shots)} shots, {len(found.text)} text lines")
    return run


def run_pegasus(ctx: Context, clip: ClipLabel) -> OptionRun:
    return _pegasus(ctx, clip, "C1-pegasus", with_transcript=False)


def run_pegasus_hybrid(ctx: Context, clip: ClipLabel) -> OptionRun:
    """Pegasus on the video plus the transcript as text: in the 3 Dec run it missed the audio-only
    claim (it does not seem to use the audio track), so this measures whether a transcript
    closes that gap, as it does for Nova."""
    return _pegasus(ctx, clip, "C1b-pegasus-transcript", with_transcript=True)


def _pegasus(ctx: Context, clip: ClipLabel, option: str, *, with_transcript: bool) -> OptionRun:
    entry = ctx.prices.models[PEGASUS_KEY]
    index = ctx.prep.index(clip.id)
    prompt = (
        f"{judge.system_prompt(ctx.speech_languages)}\n\n{judge.user_message(ctx.judge_context)}"
    )
    transcript = get_transcript(ctx, clip, ctx.transcript_engine) if with_transcript else None
    gaps: set[GapKind] = set()
    if transcript is not None:
        spoken, notes, gaps = _spoken_notes(transcript, index, ctx.speech_languages)
        speech = build_timeline([], spoken, notes)
        prompt += f"\n\nSPEECH (the transcript of the audio):\n{speech}"
    worst = seconds(clip) * entry.video_usd_per_second + (
        Decimal(judge.MAX_TOKENS) * entry.output / _TOKENS_PER_PRICE_UNIT
    )
    s3_uri = f"s3://{ctx.bucket}/{ctx.s3_key(clip)}"
    run = OptionRun(option, clip.id)

    def cost_of(reply: aws.Reply) -> Decimal:
        # Pegasus reports no token counts: the output length is estimated from its characters.
        out = Decimal(_tokens_for(len(reply.raw))) * entry.output / _TOKENS_PER_PRICE_UNIT
        return seconds(clip) * entry.video_usd_per_second + out

    try:
        reply, cost = ctx.paid(
            worst,
            lambda: aws.invoke_pegasus(
                ctx.clients["bedrock-runtime"],
                entry.model_id,
                prompt,
                s3_uri,
                ctx.bucket_owner,
                judge.MAX_TOKENS,
            ),
            cost_of,
        )
    except BudgetStopError:
        run.error = "BUDGET"
        return run
    except CallError as error:
        run.error = fail_code(error)
        run.refused = run.error.startswith("ValidationException")
        return run
    run.cost_usd, run.latency_ms = cost, reply.latency_ms
    run.notes.append("cost computed from video seconds and estimated output tokens")
    ctx.save_raw(option, clip, "video", reply.raw)
    _verified(ctx, clip, run, reply.raw, reply.stop_reason)
    if transcript is not None:
        run.gaps |= gaps
        run.cost_usd += transcript.cost_usd
        run.latency_ms += transcript.latency_ms
        if transcript_failed(index, transcript):
            run.notes.append(f"transcript failed: {transcript.error}")
            _unknown_not_pass(run)
    return finalize(run, index)


def run_nova(model_key: str, option: str) -> Callable[[Context, ClipLabel], OptionRun]:
    def run(ctx: Context, clip: ClipLabel) -> OptionRun:
        # Nova does not process a video's audio track (Nova 2 user guide), so the transcript is
        # given as text: this is a hybrid of video and transcript, not a native audio test.
        index = ctx.prep.index(clip.id)
        transcript = get_transcript(ctx, clip, ctx.transcript_engine)
        spoken, notes, gaps = _spoken_notes(transcript, index, ctx.speech_languages)
        speech = build_timeline([], spoken, notes)
        data = (ctx.clips_dir / clip.file).read_bytes()
        suffix = Path(clip.file).suffix
        rules = judge.user_message(ctx.judge_context)
        text = f"{rules}\n\nSPEECH (the audio is not in the video):\n{speech}"
        blocks: list[dict[str, Any]] = [
            {"video": {"format": VIDEO_FORMATS.get(suffix, "mp4"), "source": {"bytes": data}}},
            {"text": text},
        ]
        worst_tokens = int(seconds(clip) * NOVA_VIDEO_TOKENS_PER_SECOND_WORST) + _tokens_for(
            len(judge.system_prompt(ctx.speech_languages)) + len(text)
        )
        run = llm_call(
            ctx,
            clip,
            option,
            "video",
            model_key,
            judge.system_prompt(ctx.speech_languages),
            blocks,
            worst_tokens,
        )
        run.gaps |= gaps
        run.cost_usd += transcript.cost_usd
        run.latency_ms += transcript.latency_ms
        if transcript_failed(index, transcript):
            run.notes.append(f"transcript failed: {transcript.error}")
            _unknown_not_pass(run)
        return finalize(run, index)

    return run


OptionRunner = Callable[[Context, ClipLabel], OptionRun]

OPTION_RUNNERS: Final[dict[str, OptionRunner]] = {
    "A-baseline": run_a,
    "C4-haiku-frames": run_haiku_frames,
    "C5-terra-5-6-frames": run_terra_frames("C5-terra-5-6-frames"),
    "C6-terra-6-1-frames": run_terra_frames("C6-terra-6-1-frames"),
    "C7-sonnet-4-6-frames": run_terra_frames("C7-sonnet-4-6-frames"),
    "B-rekognition": run_b,
    "C1-pegasus": run_pegasus,
    "C1b-pegasus-transcript": run_pegasus_hybrid,
    # Nova 2 Pro is not in the Bedrock catalogue (checked 2 Dec): Nova Pro 1.0 takes video.
    "C2-nova-pro": run_nova("nova-pro", "C2-nova-pro"),
    "C3-nova-lite": run_nova("nova-2-lite", "C3-nova-lite"),
}


# ---- transcripts -----------------------------------------------------------------------------


def run_transcript(ctx: Context, clip: ClipLabel, engine: str) -> TranscriptRun:
    run = TranscriptRun(engine=engine, clip_id=clip.id)
    if engine == "transcribe":
        return _transcribe(ctx, clip, run)
    return _voxtral(ctx, clip, engine, run)


def _transcribe(ctx: Context, clip: ClipLabel, run: TranscriptRun) -> TranscriptRun:
    rates = ctx.prices.transcribe
    billed_seconds = max(Decimal(rates.min_billed_seconds), seconds(clip))
    cost = billed_seconds * rates.usd_per_second
    job = _JOB_NAME_SAFE.sub("-", f"nrc9-{ctx.run_id}-{clip.id}")
    try:
        done, _ = ctx.paid(
            cost,
            lambda: aws.transcribe_video(
                ctx.clients["transcribe"],
                ctx.clients["s3"],
                job_name=job,
                media_uri=f"s3://{ctx.bucket}/{ctx.s3_key(clip)}",
                out_bucket=ctx.bucket,
                out_key=f"{ctx.prefix}transcripts/{job}.json",
            ),
            lambda _: cost,
            job=True,
        )
    except BudgetStopError:
        run.error = "BUDGET"
        return run
    except CallError as error:
        run.error = fail_code(error)
        return run
    run.text, run.languages, run.words = done.text, done.languages, done.words
    run.cost_usd, run.latency_ms = cost, done.latency_ms
    return run


def _voxtral(ctx: Context, clip: ClipLabel, engine: str, run: TranscriptRun) -> TranscriptRun:
    entry = ctx.prices.models[engine]
    audio = ctx.prep.audio(clip.id)
    if audio is None:
        run.error = "NoAudioFile"
        return run
    blocks: list[dict[str, Any]] = [
        {"audio": {"format": "wav", "source": {"bytes": audio}}},
        {"text": VOXTRAL_PROMPT},
    ]
    worst_tokens = int(seconds(clip) * AUDIO_TOKENS_PER_SECOND_WORST) + _tokens_for(
        len(VOXTRAL_PROMPT)
    )
    worst = call_cost(entry.price(), worst_tokens, VOXTRAL_MAX_TOKENS)
    try:
        reply, cost = ctx.paid(
            worst,
            lambda: aws.converse(
                ctx.clients["bedrock-runtime"], entry.model_id, None, blocks, VOXTRAL_MAX_TOKENS
            ),
            lambda r: call_cost(entry.price(), r.input_tokens, r.output_tokens),
        )
    except BudgetStopError:
        run.error = "BUDGET"
        return run
    except CallError as error:
        run.error = fail_code(error)
        return run
    run.text, run.cost_usd, run.latency_ms = reply.raw, cost, reply.latency_ms
    return run


# ---- running ---------------------------------------------------------------------------------


def _run_one[R](
    ctx: Context,
    name: str,
    clip: ClipLabel,
    fn: Callable[[Context, ClipLabel], R],
    failed: Callable[[str], R],
) -> R:
    if name in ctx.denied:
        return failed("SKIPPED_AFTER_ACCESS_DENIED")
    result = fn(ctx, clip)
    error = getattr(result, "error", None)
    if isinstance(error, str) and error.startswith(_DENIED):
        # The login lacks access to this option: every clip would fail the same way.
        ctx.denied.add(name)
    return result


def run_options(
    ctx: Context, names: Sequence[str], clips: Sequence[ClipLabel], workers: int
) -> dict[str, list[OptionRun]]:
    out: dict[str, list[OptionRun]] = {}
    for name in names:
        runner = OPTION_RUNNERS[name]

        def one(clip: ClipLabel, name: str = name, runner: OptionRunner = runner) -> OptionRun:
            def failed(code: str) -> OptionRun:
                return OptionRun(name, clip.id, error=code)

            refused = capability_refusal(ctx, clip, name)
            return refused or _run_one(ctx, name, clip, runner, failed)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            out[name] = list(pool.map(one, clips))
        _progress(name, [(r.clip_id, r.error, r.cost_usd) for r in out[name]], ctx.spend)
    return out


def run_transcripts(
    ctx: Context, engines: Sequence[str], clips: Sequence[ClipLabel], workers: int
) -> dict[str, list[TranscriptRun]]:
    out: dict[str, list[TranscriptRun]] = {}
    for engine in engines:

        def one(clip: ClipLabel, engine: str = engine) -> TranscriptRun:
            def make(c: Context, cl: ClipLabel) -> TranscriptRun:
                return get_transcript(c, cl, engine)

            def failed(code: str) -> TranscriptRun:
                return TranscriptRun(engine, clip.id, error=code)

            return _run_one(ctx, engine, clip, make, failed)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            out[engine] = list(pool.map(one, clips))
        _progress(engine, [(r.clip_id, r.error, r.cost_usd) for r in out[engine]], ctx.spend)
    return out


def _progress(name: str, rows: Sequence[tuple[str, str | None, Decimal]], spend: Spend) -> None:
    errors = sum(1 for _, error, _ in rows if error)
    spent = sum((cost for _, _, cost in rows), Decimal(0))
    print(f"{name}: {len(rows)} clips, {errors} errors, ${spent:.4f}; total ${spend.total_usd:.4f}")


# ---- estimate and report ---------------------------------------------------------------------


def expected_usd(
    name: str, clips: Sequence[ClipLabel], prices: PriceFile, prep: Prep | None
) -> Decimal:
    """What one option should cost on expected token counts (the cap is enforced per call)."""
    judge_price = prices.models[FRAME_JUDGE_KEYS.get(name, JUDGE_MODEL)].price()
    total = Decimal(0)
    for clip in clips:
        frames = len(prep.index(clip.id).selection_a_ms) if prep else MAX_FRAMES_PER_CLIP
        prompt_tokens = PROMPT_CHARS_EXPECTED // CHARS_PER_TOKEN
        batches = math.ceil(frames / MAX_IMAGES_PER_REQUEST)
        two_judges = call_cost(judge_price, prompt_tokens, OUTPUT_TOKENS_EXPECTED) + batches * (
            call_cost(
                judge_price,
                IMAGE_TOKENS_EXPECTED * MAX_IMAGES_PER_REQUEST + prompt_tokens,
                OUTPUT_TOKENS_EXPECTED,
            )
        )
        rates = prices.rekognition_usd_per_minute
        if name == "A-baseline" or name in FRAME_JUDGE_KEYS:
            total += prices.textract_usd_per_page * frames + two_judges
        elif name == "B-rekognition":
            total += minutes(clip) * (rates.segment + rates.text + rates.labels) + two_judges
        elif name.startswith("C1"):
            entry = prices.models[PEGASUS_KEY]
            total += seconds(clip) * entry.video_usd_per_second + (
                Decimal(OUTPUT_TOKENS_EXPECTED) * entry.output / _TOKENS_PER_PRICE_UNIT
            )
        else:
            entry = prices.models["nova-pro" if name == "C2-nova-pro" else "nova-2-lite"]
            tokens_in = int(seconds(clip) * NOVA_VIDEO_TOKENS_PER_SECOND_EXPECTED)
            total += call_cost(
                entry.price(),
                tokens_in + PROMPT_CHARS_EXPECTED // CHARS_PER_TOKEN,
                OUTPUT_TOKENS_EXPECTED,
            )
    return total


def expected_transcript_usd(engine: str, clips: Sequence[ClipLabel], prices: PriceFile) -> Decimal:
    total = Decimal(0)
    for clip in clips:
        if engine == "transcribe":
            rates = prices.transcribe
            total += max(Decimal(rates.min_billed_seconds), seconds(clip)) * rates.usd_per_second
        else:
            total += call_cost(
                prices.models[engine].price(),
                int(seconds(clip) * AUDIO_TOKENS_PER_SECOND_WORST),
                OUTPUT_TOKENS_EXPECTED // 2,
            )
    return total


def render_report(
    labels: LabelFile,
    prices: PriceFile,
    options: dict[str, list[OptionRun]],
    transcripts: dict[str, list[TranscriptRun]],
    spend: Spend,
) -> str:
    option_tallies = [scoring.tally(n, labels, runs) for n, runs in options.items()]
    transcript_tallies = [
        scoring.tally_transcripts(n, labels, runs) for n, runs in transcripts.items()
    ]
    parts = [
        f"# NRC-9 video evaluation ({datetime.now(UTC).date().isoformat()})",
        f"Prompt `{judge.VIDEO_PROMPT_VERSION}`; prices {prices.published} ({prices.source}); "
        f"spent ${spend.total_usd:.4f} of a ${spend.budget_usd} cap.",
    ]
    if option_tallies:
        parts += [
            "## Options",
            scoring.render_options(option_tallies),
            scoring.render_missed(option_tallies),
        ]
        for name, runs in options.items():
            parts += [f"### {name}, clip by clip", scoring.render_clips(labels, runs)]
    if transcript_tallies:
        parts += ["## Transcripts", scoring.render_transcripts(transcript_tallies)]
    return "\n\n".join(parts) + "\n"


# ---- command line ----------------------------------------------------------------------------


def _names(raw: str, allowed: Sequence[str], what: str) -> list[str]:
    names = [n for n in (part.strip() for part in raw.split(",")) if n]
    unknown = sorted(set(names) - set(allowed))
    if unknown:
        raise SystemExit(f"unknown {what}: {', '.join(unknown)} (choose from {', '.join(allowed)})")
    return names


def _parse_s3(uri: str) -> tuple[str, str]:
    match = re.fullmatch(r"s3://([a-z0-9.-]{3,63})/(.*)", uri)
    if match is None:
        raise SystemExit("--s3-uri must look like s3://bucket/prefix/")
    prefix = match.group(2)
    return match.group(1), prefix if prefix.endswith("/") or not prefix else prefix + "/"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--options", default=",".join(DEFAULT_OPTIONS))
    parser.add_argument("--transcripts", default=",".join(TRANSCRIPT_NAMES))
    parser.add_argument(
        "--transcript-engine",
        default="transcribe",
        choices=[*TRANSCRIPT_NAMES, NO_TRANSCRIPT, ORACLE_TRANSCRIPT],
        help="the transcript options A, B, C2 and C3 read (none: audio rules stay unassessed; "
        "oracle: the labelled script, a perfect transcript)",
    )
    parser.add_argument(
        "--speech-languages",
        default="en",
        help="comma-separated speech languages the judges assess (en,es for both); the default "
        "en keeps earlier results comparable",
    )
    parser.add_argument("--clips", default="", help="comma-separated clip ids (default: all)")
    parser.add_argument("--clips-dir", type=Path, default=DEFAULT_CLIPS_DIR)
    parser.add_argument("--prep-dir", type=Path, default=DEFAULT_PREP_DIR)
    parser.add_argument("--labels", type=Path, default=LABELS_FILE)
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES)
    parser.add_argument(
        "--s3-uri", default="", help="s3://bucket/prefix/ for the clips and outputs"
    )
    parser.add_argument("--profile", default=None)
    parser.add_argument("--region", default=Settings.model_fields["aws_region"].default)
    parser.add_argument("--budget-usd", type=Decimal, default=DEFAULT_BUDGET_USD)
    parser.add_argument("--spend-file", type=Path, default=DATA_DIR / "spend.json")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true", help="estimate the cost; no AWS calls")
    parser.add_argument("--upload-only", action="store_true", help="upload the clips and stop")
    parser.add_argument("--out-md", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None, help="every run, for later scoring")
    parser.add_argument("--raw-dir", type=Path, default=None)
    args = parser.parse_args()

    labels = LabelFile.model_validate_json(args.labels.read_text("utf-8"))
    prices = PriceFile.model_validate_json(args.prices.read_text("utf-8"))
    wanted = {c for c in args.clips.split(",") if c}
    unknown_clips = sorted(wanted - {c.id for c in labels.clips})
    if unknown_clips:
        raise SystemExit(f"unknown clip id(s): {', '.join(unknown_clips)}")
    clips = [c for c in labels.clips if not wanted or c.id in wanted]
    options = _names(args.options, OPTION_NAMES, "option")
    engines = _names(args.transcripts, TRANSCRIPT_NAMES, "transcript engine")
    prep = Prep(args.prep_dir) if args.prep_dir.exists() else None
    estimate = {n: expected_usd(n, clips, prices, prep) for n in options}
    estimate |= {f"transcript:{e}": expected_transcript_usd(e, clips, prices) for e in engines}
    for name, usd in estimate.items():
        print(f"expected {name}: ${usd:.4f}")
    total = sum(estimate.values(), Decimal(0))
    print(f"expected total: ${total:.4f} against a ${args.budget_usd} cap")
    spent = Spend(args.budget_usd, args.spend_file).total_usd
    print(f"this ledger so far: ${spent:.4f}; after this run: ${spent + total:.4f}")
    if args.dry_run:
        return
    if prep is None:
        raise SystemExit("a live run needs the prepared frames (--prep-dir)")
    # Rekognition Video and Transcribe read a video only from S3; every other option sends bytes.
    reads_transcript = bool(set(options) & TRANSCRIPT_READERS) and (
        args.transcript_engine == "transcribe"
    )
    needs_s3 = (
        bool({"B-rekognition", "C1-pegasus", "C1b-pegasus-transcript"} & set(options))
        or "transcribe" in engines
        or reads_transcript
    )
    bucket, prefix = _parse_s3(args.s3_uri) if args.s3_uri else ("", "")
    if needs_s3 and not bucket:
        raise SystemExit(
            "these options need --s3-uri s3://bucket/prefix/ (Rekognition and Transcribe read "
            "only from S3); or leave out B-rekognition and transcribe, and use "
            "--transcript-engine voxtral-small or none"
        )
    spend = Spend(args.budget_usd, args.spend_file)
    clients = {
        name: aws.make_client(name, args.profile, args.region, args.timeout)
        for name in ("bedrock-runtime", "rekognition", "transcribe", "textract", "s3", "sts")
    }
    # The caller's own account owns the eval bucket; Pegasus asks for it with the S3 location.
    owner = (
        clients["sts"].get_caller_identity()["Account"]
        if {"C1-pegasus", "C1b-pegasus-transcript"} & set(options)
        else ""
    )
    graph = load_synthetic_graph()
    context = Context(
        labels=labels,
        prices=prices,
        spend=spend,
        prep=prep,
        clips_dir=args.clips_dir,
        rules=KNOWN_RULES,
        judge_context=judge.video_context(
            judge_context(graph, list(KNOWN_RULES)), STUDY_FACTS, labels
        ),
        clients=clients,
        bucket=bucket,
        prefix=prefix,
        run_id=datetime.now(UTC).strftime("%Y%m%d%H%M%S"),
        bucket_owner=owner,
        raw_dir=args.raw_dir,
        transcript_engine=args.transcript_engine,
        speech_languages=frozenset(c for c in args.speech_languages.split(",") if c),
    )
    if needs_s3 or args.upload_only:
        for clip in clips:
            path = args.clips_dir / clip.file
            aws.ensure_uploaded(clients["s3"], bucket, context.s3_key(clip), path)
        print(f"clips are in s3://{bucket}/{prefix}")
    if args.upload_only:
        return
    transcript_runs = run_transcripts(context, engines, clips, args.workers)
    option_runs = run_options(context, options, clips, args.workers)
    report = render_report(labels, prices, option_runs, transcript_runs, spend)
    if args.out_md:
        args.out_md.write_text(report, "utf-8")
    if args.out_json:
        dump = {"options": option_runs, "transcripts": transcript_runs}
        args.out_json.write_text(scoring.to_json(dump), "utf-8")
    print(report)


if __name__ == "__main__":
    main()
