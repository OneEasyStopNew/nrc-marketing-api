"""What the video job's stages store in their checkpoints (NRC-9), and how it is read back.

A checkpoint summary is plain JSON (app.services.video_stages). Each stage's summary holds
everything the later steps need, so a retry or a second job on the same file rebuilds the stage's
result without calling the tool or the provider again:

- OCR: the clip's duration and the sampling (instants, how far they cover, how many were skipped)
  and, per sampled frame, whether its OCR failed and the lines read with their box, lowest word
  confidence and measured contrast. The frames' pictures are not kept. The lines are stored once,
  in the OCR_BATCH checkpoints (a few frames each) that the OCR summary refers to.
- TRANSCRIPT: the words with their times (the transcriber's own timebase), the languages found.
- JUDGE: the verified answer of the one video model call and what it cost.

A summary that does not read back as written is a fault in the stage's code, not in the video:
it raises VideoStageError (the job fails at once with that code).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import VideoStageError
from app.models.enums import VideoFindingSource, VideoGapKind
from app.schemas.validations import RuleResultValue
from app.services.providers.video import TimedWord, Transcript
from app.services.video_checks import Box
from app.services.video_frames import SampledFrame, Sampling
from app.services.video_judging import (
    VerifiedVideoAnswer,
    VideoFindingResult,
    VideoGap,
    VideoJudgement,
    VideoRuleVerdict,
)
from app.services.video_timeline import FrameText, TextLine

# Bumped when a summary's layout, or how a value in it is measured (the contrast estimate),
# changes: part of each stage's tool version, so an old checkpoint is never read as a new one.
# s2: audio_decodable. s3: the lines of the frames are in the batch checkpoints the summary names,
# not copied into it (a captioned clip's copy went over the size cap).
OCR_STAGE_FORMAT: Final = "s3"
# t2: each word's confidence and whether the languages were named by the language check.
TRANSCRIPT_STAGE_FORMAT: Final = "t2"
# Frames of a clip and lines of a frame: far above any real clip; the summary size cap bounds the
# rest.
MAX_FRAMES: Final = 600
MAX_LINES_PER_FRAME: Final = 200
_MAX_WORDS: Final = 20_000
_MAX_RULES: Final = 50
_MAX_FINDINGS: Final = 20
_COORDINATE_DIGITS: Final = 4
_CONTRAST_DIGITS: Final = 2


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# [text, box or null, lowest word confidence or null, contrast or null]: compact, because a clip
# has up to MAX_FRAMES frames of lines.
_LineRecord = tuple[str, tuple[float, float, float, float] | None, float | None, float | None]


class FrameRecord(_Record):
    ms: int = Field(ge=0)
    failed: bool = False
    lines: list[_LineRecord] = Field(default_factory=list, max_length=MAX_LINES_PER_FRAME)


class FramesCheckpoint(_Record):
    frames: list[FrameRecord] = Field(max_length=MAX_FRAMES)


class OcrCheckpoint(_Record):
    engine_version: str = Field(min_length=1, max_length=64)
    is_simulated: bool
    duration_ms: int = Field(ge=1)
    interval_ms: int = Field(ge=1)
    covered_ms: int = Field(ge=0)
    skipped: int = Field(ge=0)
    # Whether the first audio track decoded (checked while the file was at hand); None for a clip
    # without sound.
    audio_decodable: bool | None = None
    # Each frame's instant and whether its OCR failed. When `batches` is not empty the lines are
    # not here: they are in the OCR_BATCH checkpoints named by `batches`, in order (rehydrated_ocr
    # puts them back).
    frames: list[FrameRecord] = Field(max_length=MAX_FRAMES)
    batches: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=MAX_FRAMES
    )


class TranscriptCheckpoint(_Record):
    engine_version: str = Field(min_length=1, max_length=64)
    is_simulated: bool
    latency_ms: int = Field(ge=0)
    languages: list[str] = Field(max_length=20)
    words: list[tuple[str, int, int]] = Field(max_length=_MAX_WORDS)
    # One per word, or empty when the engine gave none.
    confidences: list[float | None] = Field(default_factory=list, max_length=_MAX_WORDS)
    language_checked: bool = False


class FindingRecord(_Record):
    excerpt: str | None
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    where: VideoFindingSource | None


class VerdictRecord(_Record):
    # The three the verifier lets through (it refuses NOT_APPLICABLE and NEEDS_REVIEW).
    result: Literal[RuleResultValue.PASS, RuleResultValue.FAIL, RuleResultValue.UNABLE_TO_ASSESS]
    explanation: str
    evidence_node_keys: list[str]
    findings: list[FindingRecord] = Field(max_length=_MAX_FINDINGS)


class GapRecord(_Record):
    kind: VideoGapKind
    start_ms: int | None
    end_ms: int | None


class JudgeCheckpoint(_Record):
    model_id: str = Field(min_length=1, max_length=200)
    prompt_version: str = Field(min_length=1, max_length=64)
    is_simulated: bool
    attempts: int = Field(ge=1)
    # Decimal as text: never a float.
    cost_usd: str
    latency_ms: int = Field(ge=0)
    aimed_at_checker: bool
    verdicts: dict[str, VerdictRecord] = Field(max_length=_MAX_RULES)
    gaps: list[GapRecord] = Field(max_length=20)


def _read[M: BaseModel](model: type[M], summary: dict[str, object]) -> M:
    try:
        return model.model_validate(summary)
    except ValidationError:
        # Not chained: the message would echo the stored text.
        raise VideoStageError("A stage checkpoint is not in the layout the job wrote.") from None


# ---- OCR


def _rounded(box: Box) -> Box:
    x0, y0, x1, y1 = (round(edge, _COORDINATE_DIGITS) for edge in box)
    return (x0, y0, x1, y1)


def ocr_summary(
    *,
    engine_version: str,
    is_simulated: bool,
    duration_ms: int,
    interval_ms: int,
    sampling: Sampling,
    frames: list[FrameText],
    audio_decodable: bool | None = None,
    batches: Sequence[str] | None = None,
) -> dict[str, object]:
    """The OCR stage's summary. With `batches` (the tool versions of the OCR_BATCH checkpoints
    that hold the frames, in order) the lines are left out and only referred to: a clip of small
    print can have more lines than one summary may hold, and the batches already store them."""
    record = OcrCheckpoint(
        engine_version=engine_version,
        is_simulated=is_simulated,
        duration_ms=duration_ms,
        interval_ms=interval_ms,
        covered_ms=sampling.covered_ms,
        skipped=sampling.skipped_count,
        audio_decodable=audio_decodable,
        frames=_frame_records(frames, with_lines=batches is None),
        batches=[] if batches is None else list(batches),
    )
    return record.model_dump(mode="json")


def rehydrated_ocr(
    summary: dict[str, object], batch_summaries: Sequence[dict[str, object]]
) -> dict[str, object]:
    """The OCR summary with its frames' lines put back from the batch checkpoints it refers to.

    Raises:
        VideoStageError: a summary that is not in the layout, or batches that do not hold the
            frames the summary lists (a fault in the stage's code, not in the video).
    """
    record = _read(OcrCheckpoint, summary)
    if not record.batches:
        return summary
    frames = [frame for batch in batch_summaries for frame in _read(FramesCheckpoint, batch).frames]
    if [(f.ms, f.failed) for f in frames] != [(f.ms, f.failed) for f in record.frames]:
        raise VideoStageError("The OCR batches do not match the OCR checkpoint.")
    return {
        **summary,
        "batches": [],
        "frames": [frame.model_dump(mode="json") for frame in frames],
    }


def _frame_records(frames: list[FrameText], *, with_lines: bool = True) -> list[FrameRecord]:
    return [
        FrameRecord(
            ms=frame.ms,
            failed=frame.failed,
            lines=[]
            if not with_lines
            else [
                (
                    line.text,
                    None if line.box is None else _rounded(line.box),
                    line.min_confidence,
                    None if line.contrast is None else round(line.contrast, _CONTRAST_DIGITS),
                )
                for line in frame.lines
            ],
        )
        for frame in frames
    ]


def _frame_texts(records: list[FrameRecord]) -> list[FrameText]:
    return [
        FrameText(
            ms=frame.ms, failed=frame.failed, lines=tuple(TextLine(*line) for line in frame.lines)
        )
        for frame in records
    ]


def frames_summary(frames: list[FrameText]) -> dict[str, object]:
    """The frames of one OCR batch (a few frames of a clip), kept so that a retry that was
    interrupted later in the clip does not read them again."""
    return FramesCheckpoint(frames=_frame_records(frames)).model_dump(mode="json")


def read_frames(summary: dict[str, object]) -> list[FrameText]:
    return _frame_texts(_read(FramesCheckpoint, summary).frames)


@dataclass(frozen=True, slots=True)
class OcrStage:
    # What a finished OCR stage gives the later steps. The frames' pictures were not kept, so
    # Sampling holds empty JPEGs: everything after this stage reads only their instants.
    checkpoint: OcrCheckpoint

    @property
    def sampling(self) -> Sampling:
        return Sampling(
            frames=tuple(SampledFrame(ms=frame.ms, jpeg=b"") for frame in self.checkpoint.frames),
            covered_ms=self.checkpoint.covered_ms,
            skipped_count=self.checkpoint.skipped,
        )

    @property
    def frames(self) -> list[FrameText]:
        return _frame_texts(self.checkpoint.frames)


def read_ocr(summary: dict[str, object]) -> OcrStage:
    return OcrStage(checkpoint=_read(OcrCheckpoint, summary))


# ---- transcript


def transcript_summary(transcript: Transcript, *, is_simulated: bool) -> dict[str, object]:
    return TranscriptCheckpoint(
        engine_version=transcript.engine_version,
        is_simulated=is_simulated,
        latency_ms=transcript.latency_ms,
        languages=sorted(transcript.languages),
        words=[(word.text, word.start_ms, word.end_ms) for word in transcript.words],
        confidences=list(transcript.word_confidences),
        language_checked=transcript.language_checked,
    ).model_dump(mode="json")


def read_transcript(summary: dict[str, object]) -> tuple[Transcript, bool]:
    """The transcript and whether a simulator made it."""
    record = _read(TranscriptCheckpoint, summary)
    words = tuple(TimedWord(*word) for word in record.words)
    return Transcript(
        text=" ".join(word.text for word in words),
        languages=frozenset(record.languages),
        words=words,
        engine_version=record.engine_version,
        latency_ms=record.latency_ms,
        word_confidences=tuple(record.confidences),
        language_checked=record.language_checked,
    ), record.is_simulated


# ---- judge


def judge_summary(judgement: VideoJudgement) -> dict[str, object]:
    """The verified answer of a judgement to store. Only an answer that verified is stored.

    Raises:
        VideoStageError: the judgement has no verified answer.
    """
    answer = judgement.answer
    if answer is None:
        raise VideoStageError("Only a verified judge answer is stored in a checkpoint.")
    return JudgeCheckpoint(
        model_id=judgement.model_id,
        prompt_version=judgement.prompt_version,
        is_simulated=judgement.is_simulated,
        attempts=judgement.attempts,
        cost_usd=str(judgement.cost_usd),
        latency_ms=judgement.latency_ms,
        aimed_at_checker=judgement.aimed_at_checker,
        verdicts={
            rule_id: VerdictRecord(
                result=verdict.result,
                explanation=verdict.explanation,
                evidence_node_keys=list(verdict.evidence_node_keys),
                findings=[
                    FindingRecord(
                        excerpt=item.excerpt,
                        start_ms=item.span[0],
                        end_ms=item.span[1],
                        where=item.where,
                    )
                    for item in verdict.findings
                ],
            )
            for rule_id, verdict in answer.verdicts.items()
        },
        gaps=[
            GapRecord(
                kind=gap.kind,
                start_ms=None if gap.span is None else gap.span[0],
                end_ms=None if gap.span is None else gap.span[1],
            )
            for gap in answer.gaps
        ],
    ).model_dump(mode="json")


def read_judgement(summary: dict[str, object]) -> VideoJudgement:
    record = _read(JudgeCheckpoint, summary)
    try:
        cost = Decimal(record.cost_usd)
    except ArithmeticError:
        cost = Decimal("NaN")
    if not cost.is_finite() or cost < 0:
        raise VideoStageError("A stage checkpoint is not in the layout the job wrote.")
    answer = VerifiedVideoAnswer(
        verdicts={
            rule_id: VideoRuleVerdict(
                rule_id=rule_id,
                result=verdict.result,
                explanation=verdict.explanation,
                evidence_node_keys=tuple(verdict.evidence_node_keys),
                findings=tuple(
                    VideoFindingResult(item.excerpt, (item.start_ms, item.end_ms), item.where)
                    for item in verdict.findings
                ),
            )
            for rule_id, verdict in record.verdicts.items()
        },
        gaps=tuple(
            VideoGap(
                gap.kind,
                None if gap.start_ms is None or gap.end_ms is None else (gap.start_ms, gap.end_ms),
            )
            for gap in record.gaps
        ),
    )
    return VideoJudgement(
        answer=answer,
        failure=None,
        attempts=record.attempts,
        cost_usd=cost,
        latency_ms=record.latency_ms,
        model_id=record.model_id,
        is_simulated=record.is_simulated,
        prompt_version=record.prompt_version,
        aimed_at_checker=record.aimed_at_checker,
    )
