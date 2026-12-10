# What the video job's stages store in their checkpoints and read back (NRC-9): everything the later
# steps need, in plain JSON, and a clear typed error for one that is not what the job wrote. Pure
# functions, no database.

import json
from decimal import Decimal
from typing import Any

import pytest

from app.core.errors import VideoStageError
from app.models.enums import JudgeFailure, VideoFindingSource, VideoGapKind
from app.schemas.validations import RuleResultValue
from app.services.providers.video import TimedWord, Transcript
from app.services.video_checkpoints import (
    MAX_FRAMES,
    MAX_LINES_PER_FRAME,
    frames_summary,
    judge_summary,
    ocr_summary,
    read_frames,
    read_judgement,
    read_ocr,
    read_transcript,
    rehydrated_ocr,
    transcript_summary,
)
from app.services.video_frames import SampledFrame, Sampling
from app.services.video_judging import (
    VerifiedVideoAnswer,
    VideoFindingResult,
    VideoGap,
    VideoJudgement,
    VideoRuleVerdict,
)
from app.services.video_stages import MAX_SUMMARY_BYTES
from app.services.video_timeline import FrameText, TextLine


def _frames() -> list[FrameText]:
    return [
        FrameText(
            ms=0,
            lines=(
                TextLine("Join our study", (0.1, 0.2, 0.5, 0.3), 98.5, 12.34),
                TextLine("No box", None, None, None),
            ),
        ),
        FrameText(ms=1000, failed=True),
    ]


def _ocr_summary() -> dict[str, object]:
    sampling = Sampling(
        frames=(SampledFrame(0, b"jpeg"), SampledFrame(1000, b"jpeg")),
        covered_ms=2000,
        skipped_count=3,
    )
    return ocr_summary(
        engine_version="test-ocr",
        is_simulated=False,
        duration_ms=5000,
        interval_ms=1000,
        sampling=sampling,
        frames=_frames(),
    )


def test_the_ocr_stage_gives_back_the_sampling_and_the_text_it_read() -> None:
    stage = read_ocr(_ocr_summary())

    assert stage.frames == _frames()
    sampling = stage.sampling
    assert [frame.ms for frame in sampling.frames] == [0, 1000]
    assert (sampling.covered_ms, sampling.skipped_count) == (2000, 3)
    # The pictures are not kept.
    assert all(frame.jpeg == b"" for frame in sampling.frames)
    assert (stage.checkpoint.engine_version, stage.checkpoint.duration_ms) == ("test-ocr", 5000)
    assert stage.checkpoint.is_simulated is False


@pytest.mark.parametrize("decodable", [True, False, None])
def test_whether_the_sound_decoded_is_kept_with_the_ocr_stage(decodable: bool | None) -> None:
    sampling = Sampling(frames=(SampledFrame(ms=0, jpeg=b""),), covered_ms=1000, skipped_count=0)
    summary = ocr_summary(
        engine_version="test-ocr",
        is_simulated=False,
        duration_ms=1000,
        interval_ms=1000,
        sampling=sampling,
        frames=_frames(),
        audio_decodable=decodable,
    )

    assert read_ocr(summary).checkpoint.audio_decodable is decodable


def test_an_ocr_checkpoint_without_the_audio_field_reads_as_not_checked() -> None:
    summary = _ocr_summary()
    summary.pop("audio_decodable")

    assert read_ocr(summary).checkpoint.audio_decodable is None


def test_a_batch_of_frames_reads_back_as_it_was_written() -> None:
    summary = frames_summary(_frames())

    assert json.loads(json.dumps(summary)) == summary
    assert read_frames(summary) == _frames()


def test_a_batch_that_is_not_what_the_job_wrote_is_a_typed_error() -> None:
    with pytest.raises(VideoStageError, match="not in the layout"):
        read_frames({"frames": [{"ms": -1}]})
    with pytest.raises(VideoStageError, match="not in the layout"):
        read_frames({"frames": [], "extra": 1})


def test_the_ocr_summary_is_plain_json_with_boxes_and_contrast_rounded() -> None:
    frames = [FrameText(ms=0, lines=(TextLine("x", (0.123456, 0.2, 0.7, 0.8), 90.0, 4.56789),))]
    sampling = Sampling(frames=(SampledFrame(0, b""),), covered_ms=1000, skipped_count=0)

    summary = ocr_summary(
        engine_version="e",
        is_simulated=True,
        duration_ms=1000,
        interval_ms=1000,
        sampling=sampling,
        frames=frames,
    )

    assert json.loads(json.dumps(summary)) == summary
    [frame] = read_ocr(summary).frames
    assert frame.lines[0].box == (0.1235, 0.2, 0.7, 0.8)
    assert frame.lines[0].contrast == 4.57
    assert read_ocr(summary).checkpoint.is_simulated is True


def test_a_clip_of_the_most_frames_with_a_realistic_amount_of_text_fits_the_summary_cap() -> None:
    # 120 frames (the default cap on frames) of 20 lines of 50 characters each.
    line = TextLine(
        "a line of fifty characters, give or take a few..", (0.1, 0.1, 0.9, 0.2), 99.0, 7.5
    )
    frames = [FrameText(ms=i * 1000, lines=(line,) * 20) for i in range(120)]
    sampling = Sampling(tuple(SampledFrame(frame.ms, b"") for frame in frames), 120_000, 0)

    summary = ocr_summary(
        engine_version="e",
        is_simulated=False,
        duration_ms=120_000,
        interval_ms=1000,
        sampling=sampling,
        frames=frames,
    )

    assert len(json.dumps(summary).encode()) < MAX_SUMMARY_BYTES


def _crowded_clip(count: int) -> tuple[list[FrameText], Sampling]:
    # Small print on every frame: 60 lines of 80 characters, far past the cap if the lines of all
    # frames sit in one summary (api#57: Textract was paid, then VIDEO_STAGE_INVALID every retry).
    line = TextLine("x" * 80, (0.1, 0.1, 0.9, 0.2), 99.0, 7.5)
    frames = [FrameText(ms=i * 1000, lines=(line,) * 60) for i in range(count)]
    sampling = Sampling(tuple(SampledFrame(f.ms, b"") for f in frames), count * 1000, 0)
    return frames, sampling


def test_the_ocr_summary_of_the_longest_clip_refers_to_its_batches_and_fits_the_cap() -> None:
    frames, sampling = _crowded_clip(MAX_FRAMES)
    batches = [frames[i : i + 10] for i in range(0, len(frames), 10)]

    summary = ocr_summary(
        engine_version="e",
        is_simulated=False,
        duration_ms=MAX_FRAMES * 1000,
        interval_ms=1000,
        sampling=sampling,
        frames=frames,
        batches=[f"ocr-batch:h:{i * 10}" for i in range(len(batches))],
    )

    assert len(json.dumps(summary).encode()) < MAX_SUMMARY_BYTES
    # Each batch, which is stored by itself, fits as well.
    assert all(
        len(json.dumps(frames_summary(batch)).encode()) < MAX_SUMMARY_BYTES for batch in batches
    )
    stage = read_ocr(rehydrated_ocr(summary, [frames_summary(batch) for batch in batches]))
    assert stage.frames == frames
    assert stage.checkpoint.batches == []


def test_batches_that_do_not_match_the_ocr_checkpoint_are_a_typed_error() -> None:
    frames, sampling = _crowded_clip(20)
    summary = ocr_summary(
        engine_version="e",
        is_simulated=False,
        duration_ms=20_000,
        interval_ms=1000,
        sampling=sampling,
        frames=frames,
        batches=["ocr-batch:h:0", "ocr-batch:h:10"],
    )

    with pytest.raises(VideoStageError, match="do not match"):
        rehydrated_ocr(summary, [frames_summary(frames[:10]), frames_summary(frames[:10])])
    with pytest.raises(VideoStageError, match="do not match"):
        rehydrated_ocr(summary, [frames_summary(frames[:10])])


def test_more_frames_or_lines_than_a_checkpoint_holds_are_refused_when_read() -> None:
    summary = _ocr_summary()
    frames: Any = summary["frames"]
    crowded = {
        **summary,
        "frames": [{"ms": 0, "lines": [["x", None, None, None]] * (MAX_LINES_PER_FRAME + 1)}],
    }
    endless = {**summary, "frames": [{"ms": i} for i in range(MAX_FRAMES + 1)]}

    assert len(frames) == 2
    with pytest.raises(VideoStageError, match="not in the layout"):
        read_ocr(crowded)
    with pytest.raises(VideoStageError, match="not in the layout"):
        read_ocr(endless)


@pytest.mark.parametrize(
    "damage",
    [
        {"frames": "none"},
        {"duration_ms": 0},
        {"unknown_field": 1},
        {"frames": [{"ms": -1}]},
        {"frames": [{"ms": 0, "lines": [["text", [0.1, 0.2], None, None]]}]},
    ],
    ids=["frames", "duration", "extra field", "negative instant", "short box"],
)
def test_an_ocr_summary_that_is_not_what_the_job_wrote_is_a_typed_error(
    damage: dict[str, object],
) -> None:
    with pytest.raises(VideoStageError, match="not in the layout"):
        read_ocr({**_ocr_summary(), **damage})


def test_a_missing_field_is_a_typed_error_not_a_key_error() -> None:
    summary = _ocr_summary()
    del summary["engine_version"]

    with pytest.raises(VideoStageError, match="not in the layout"):
        read_ocr(summary)


# ---- transcript


def _transcript() -> Transcript:
    return Transcript(
        text="Hello, world",
        languages=frozenset({"es", "en"}),
        words=(TimedWord("Hello", 40, 500), TimedWord("world", 520, 1234)),
        engine_version="transcribe-batch-lang-id-v1",
        latency_ms=123,
    )


def test_the_transcript_stage_keeps_the_words_in_the_original_timebase() -> None:
    summary = transcript_summary(_transcript(), is_simulated=False)

    transcript, simulated = read_transcript(summary)

    assert transcript.words == _transcript().words
    assert transcript.languages == frozenset({"en", "es"})
    assert (transcript.engine_version, transcript.latency_ms) == (
        "transcribe-batch-lang-id-v1",
        123,
    )
    assert simulated is False
    assert json.loads(json.dumps(summary)) == summary
    assert read_transcript(transcript_summary(_transcript(), is_simulated=True))[1] is True


def test_the_transcript_stage_keeps_the_word_confidences_and_the_language_check() -> None:
    sure = Transcript(
        text="Hello, world",
        languages=frozenset({"en", "fr"}),
        words=(TimedWord("Hello", 40, 500), TimedWord("world", 520, 1234)),
        engine_version="transcribe-batch-lang-id-v2",
        latency_ms=1,
        word_confidences=(0.97, None),
        language_checked=True,
    )

    transcript, _ = read_transcript(transcript_summary(sure, is_simulated=False))

    assert transcript.word_confidences == (0.97, None)
    assert transcript.language_checked is True
    # A transcript with neither reads back with neither.
    plain, _ = read_transcript(transcript_summary(_transcript(), is_simulated=False))
    assert (plain.word_confidences, plain.language_checked) == ((), False)


def test_a_transcript_summary_that_is_not_what_the_job_wrote_is_a_typed_error() -> None:
    summary = transcript_summary(_transcript(), is_simulated=False)

    with pytest.raises(VideoStageError, match="not in the layout"):
        read_transcript({**summary, "words": [["Hello", "soon", 500]]})


# ---- judge


def _judgement(answer: VerifiedVideoAnswer | None = None) -> VideoJudgement:
    verdicts = {
        "REC-01": VideoRuleVerdict(
            rule_id="REC-01",
            result=RuleResultValue.FAIL,
            explanation="breaks the rule",
            evidence_node_keys=("N-1",),
            findings=(
                VideoFindingResult("a cure", (1000, 1400), VideoFindingSource.OVERLAY),
                VideoFindingResult(None, (2000, 3000), None),
            ),
        ),
        "REC-02": VideoRuleVerdict(
            rule_id="REC-02",
            result=RuleResultValue.PASS,
            explanation="ok",
            evidence_node_keys=(),
            findings=(),
        ),
    }
    return VideoJudgement(
        answer=answer
        or VerifiedVideoAnswer(
            verdicts=verdicts,
            gaps=(
                VideoGap(VideoGapKind.NO_AUDIO, None),
                VideoGap(VideoGapKind.AUDIO_UNDECODABLE, (0, 500)),
            ),
        ),
        failure=None,
        attempts=2,
        cost_usd=Decimal("0.0123456"),
        latency_ms=900,
        model_id="video-model-a",
        is_simulated=False,
        aimed_at_checker=True,
    )


def test_the_verified_answer_comes_back_as_it_was_and_its_cost_stays_a_decimal() -> None:
    original = _judgement()

    again = read_judgement(judge_summary(original))

    assert again == original
    assert isinstance(again.cost_usd, Decimal)
    assert json.loads(json.dumps(judge_summary(original))) == judge_summary(original)


def test_a_judgement_without_a_verified_answer_is_never_a_checkpoint() -> None:
    failed = VideoJudgement(
        answer=None,
        failure=JudgeFailure.MALFORMED,
        attempts=2,
        cost_usd=Decimal(0),
        latency_ms=0,
        model_id="video-model-a",
        is_simulated=False,
    )

    with pytest.raises(VideoStageError, match="Only a verified judge answer"):
        judge_summary(failed)


@pytest.mark.parametrize("result", ["NEEDS_REVIEW", "NOT_APPLICABLE", "MAYBE"])
def test_a_stored_verdict_the_verifier_would_have_refused_is_refused_when_read(
    result: str,
) -> None:
    summary: Any = judge_summary(_judgement())
    summary["verdicts"]["REC-02"]["result"] = result

    with pytest.raises(VideoStageError, match="not in the layout"):
        read_judgement(summary)


@pytest.mark.parametrize("cost", ["not a number", "NaN", "Infinity", "-1", ""])
def test_a_cost_that_is_not_a_number_is_a_typed_error(cost: str) -> None:
    summary: Any = judge_summary(_judgement())
    summary["cost_usd"] = cost

    with pytest.raises(VideoStageError, match="not in the layout"):
        read_judgement(summary)
