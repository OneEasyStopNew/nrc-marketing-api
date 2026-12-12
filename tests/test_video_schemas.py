"""NRC-9 video additions to the validation contract: bounds, forbidden extras, and that image and
text documents do not change. Pure unit tests, no database."""

from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.enums import Outcome, Severity, VideoFindingSource
from app.schemas.validations import (
    MAX_EVIDENCE_FRAMES,
    MAX_TRANSCRIPT_EXCERPT_CHARS,
    AudioCoverage,
    Finding,
    FrameCoverage,
    SourceReference,
    TimeSpan,
    ValidationRunRead,
    VideoCoverage,
    VideoEvidence,
)
from app.services.providers.video import Transcript
from app.services.validations import StoredResult
from app.services.video_coverage import AudioInput, CoverageInput, build_coverage
from app.services.video_frames import SampledFrame, Sampling


def evidence(**overrides: Any) -> dict[str, Any]:
    return {
        "start_ms": 1000,
        "end_ms": 2000,
        "source": "OVERLAY",
        "frame_ms": [1000, 2000],
        "transcript_text": None,
        "region": None,
        **overrides,
    }


def coverage() -> VideoCoverage:
    frames = tuple(SampledFrame(ms=index * 1000, jpeg=b"") for index in range(3))
    speech = Transcript(
        text="", languages=frozenset({"en"}), words=(), engine_version="v1", latency_ms=1
    )
    return build_coverage(
        CoverageInput(
            duration_ms=2500,
            interval_ms=1000,
            sampling=Sampling(frames=frames, covered_ms=2500, skipped_count=0),
            ocr_failed_ms=frozenset(),
            audio=AudioInput(has_audio=True, transcript=speech),
            supported_languages=frozenset({"en"}),
        )
    )


def finding(**overrides: Any) -> Finding:
    return Finding(
        rule_id="REC-01",
        rule_version=1,
        severity=Severity.MAJOR,
        explanation="x",
        source=SourceReference(source_id="s", clause="1"),
        needs_human_decision=False,
        **overrides,
    )


def run_read(**overrides: Any) -> ValidationRunRead:
    return ValidationRunRead(
        validation_run_id=uuid4(),
        input_kind="video",
        creative_version=1,
        state="SUCCEEDED",
        outcome=Outcome.PASS,
        is_current=True,
        evaluated_at=None,
        job_id=uuid4(),
        input_hash="h",
        asset_id=None,
        study_snapshot_version=1,
        policy_bundle_version=1,
        gates=[],
        rule_results=[],
        findings=[],
        coverage_gaps=[],
        **overrides,
    )


def test_video_evidence_accepts_a_finding_with_its_place_in_the_video() -> None:
    parsed = VideoEvidence.model_validate(
        evidence(source="AUDIO", transcript_text="this cures", frame_ms=[0])
    )

    assert parsed.source is VideoFindingSource.AUDIO
    assert (parsed.start_ms, parsed.end_ms) == (1000, 2000)


def test_video_evidence_refuses_an_end_before_the_start_and_accepts_equal_times() -> None:
    with pytest.raises(ValidationError, match="end_ms must not be before start_ms"):
        VideoEvidence.model_validate(evidence(start_ms=2000, end_ms=1999))

    assert VideoEvidence.model_validate(evidence(start_ms=2000, end_ms=2000)).end_ms == 2000


@pytest.mark.parametrize("field", ["start_ms", "end_ms"])
def test_video_evidence_refuses_negative_times(field: str) -> None:
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        VideoEvidence.model_validate(evidence(**{field: -1}))


def test_video_evidence_refuses_a_negative_frame_time() -> None:
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        VideoEvidence.model_validate(evidence(frame_ms=[-1]))


def test_video_evidence_takes_twenty_frames_and_refuses_twenty_one() -> None:
    assert MAX_EVIDENCE_FRAMES == 20
    VideoEvidence.model_validate(evidence(frame_ms=list(range(20))))

    with pytest.raises(ValidationError, match="at most 20 items"):
        VideoEvidence.model_validate(evidence(frame_ms=list(range(21))))


def test_video_evidence_takes_500_characters_of_speech_and_refuses_501() -> None:
    assert MAX_TRANSCRIPT_EXCERPT_CHARS == 500
    VideoEvidence.model_validate(evidence(transcript_text="a" * 500))

    with pytest.raises(ValidationError, match="at most 500 characters"):
        VideoEvidence.model_validate(evidence(transcript_text="a" * 501))
    with pytest.raises(ValidationError, match="at least 1 character"):
        VideoEvidence.model_validate(evidence(transcript_text=""))


def test_video_evidence_refuses_an_unknown_field_and_an_unknown_source() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        VideoEvidence.model_validate(evidence(speaker="a"))
    with pytest.raises(ValidationError, match="Input should be"):
        VideoEvidence.model_validate(evidence(source="smell"))


def test_video_evidence_reuses_the_image_region_bounds() -> None:
    parsed = VideoEvidence.model_validate(
        evidence(region={"x": 0.1, "y": 0.2, "width": 0.5, "height": 0.1})
    )

    assert parsed.region is not None
    with pytest.raises(ValidationError, match="less than or equal to 1"):
        VideoEvidence.model_validate(
            evidence(region={"x": 0.1, "y": 0.2, "width": 1.5, "height": 0.1})
        )


def test_a_time_span_refuses_an_inverted_or_negative_interval() -> None:
    with pytest.raises(ValidationError, match="end_ms must not be before start_ms"):
        TimeSpan(start_ms=5, end_ms=4)
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        TimeSpan(start_ms=-1, end_ms=4)


def test_the_frame_counts_must_add_up() -> None:
    fields = {
        "strategy": "FIXED_INTERVAL",
        "interval_ms": 1000,
        "sampled": 3,
        "skipped": 0,
        "covered_ms": 3000,
        "ocr_read": 2,
        "ocr_failed": 1,
    }
    assert FrameCoverage.model_validate(fields).ocr_failed == 1

    with pytest.raises(ValidationError, match="ocr_read plus ocr_failed must equal sampled"):
        FrameCoverage.model_validate({**fields, "ocr_failed": 2})


def test_the_audio_status_must_be_one_of_the_enum() -> None:
    fields = {"status": "PROCESSED", "processed_ms": 0, "languages": []}
    AudioCoverage.model_validate(fields)

    with pytest.raises(ValidationError, match="Input should be"):
        AudioCoverage.model_validate({**fields, "status": "MAYBE"})
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        AudioCoverage.model_validate({**fields, "processed_ms": -1})


def test_the_manifest_refuses_an_unknown_field_and_a_missing_sampling_note() -> None:
    document = coverage().model_dump(mode="json")
    VideoCoverage.model_validate(document)

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        VideoCoverage.model_validate({**document, "all_frames_checked": True})
    without_note = {key: value for key, value in document.items() if key != "sampling_note"}
    with pytest.raises(ValidationError, match="sampling_note"):
        VideoCoverage.model_validate(without_note)


def test_the_manifest_round_trips_through_json() -> None:
    manifest = coverage()

    assert VideoCoverage.model_validate(manifest.model_dump(mode="json")) == manifest


def test_image_and_text_documents_do_not_change() -> None:
    # The new fields are left out when unset, so every existing document stays as it was.
    assert "video" not in finding().model_dump(mode="json")
    assert "video_coverage" not in run_read().model_dump(mode="json")
    stored = StoredResult(gates=[], rule_results=[], findings=[finding()], coverage_gaps=[])
    dumped = stored.model_dump(mode="json")
    assert "video_coverage" not in dumped
    assert "video" not in dumped["findings"][0]


def test_video_documents_carry_the_new_fields_and_read_back() -> None:
    placed = finding(video=VideoEvidence.model_validate(evidence()))
    stored = StoredResult(
        gates=[], rule_results=[], findings=[placed], coverage_gaps=[], video_coverage=coverage()
    )

    dumped = stored.model_dump(mode="json")
    read = StoredResult.model_validate(dumped)

    assert dumped["findings"][0]["video"]["start_ms"] == 1000
    assert dumped["video_coverage"]["frames"]["sampled"] == 3
    assert read == stored
    assert run_read(video_coverage=coverage()).model_dump(mode="json")["video_coverage"]
