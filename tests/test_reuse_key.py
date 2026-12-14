"""The validation reuse key (NRC-7): a stored result is reused only for an equal key, so every
input that can change the result must change the key, and nothing that can't should be in it.
"""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from app.core.config import Settings, get_settings
from app.models.enums import Channel, Language, PolicyLanguage, PostFormat, ValidationInputKind
from app.schemas.policies import PolicyBundleRead
from app.schemas.tenancy import StudyFacts
from app.services import judging, rules, validations, video_judging
from app.services.providers import ocr as ocr_module
from app.services.providers import video as video_module
from app.services.providers.text_judge import (
    CLAUDE_SONNET_4_6_MODEL_ID,
    MISTRAL_LARGE_3_MODEL_ID,
    NOVA_LITE_MODEL_ID,
)
from app.services.providers.video import PEGASUS_1_5_MODEL_ID
from scripts.seed_demo import DEMO_POLICY_NAME, SYNTHETIC_FACTS

BUNDLE_ID = UUID("00000000-0000-4000-8000-000000000001")
SNAPSHOT_ID = UUID("00000000-0000-4000-8000-000000000002")
STUDY_ID = UUID("00000000-0000-4000-8000-000000000003")
DAY = date(2026, 11, 26)

BASE_TARGET = validations.Target(
    prompt="Join a study for adults with asthma.",
    caption="Learn more about the study.",
    language=Language.EN,
    channel=Channel.FACEBOOK,
    post_format=PostFormat.FEED_IMAGE,
    facts=StudyFacts.model_validate(SYNTHETIC_FACTS),
    study_id=STUDY_ID,
    snapshot_id=SNAPSHOT_ID,
    snapshot_version=1,
)


def _policy(bundle_id: UUID = BUNDLE_ID, version: int = 1) -> PolicyBundleRead:
    # Only the bundle id and version reach the key.
    return PolicyBundleRead(
        policy_bundle_id=bundle_id,
        version=version,
        name=DEMO_POLICY_NAME,
        source_ref="synthetic:test",
        is_synthetic=True,
        approved_by="synthetic-fixture",
        approved_at=datetime(2026, 11, 1, tzinfo=UTC),
        rules=[],
    )


def _settings(**update: Any) -> Settings:
    return get_settings().model_copy(
        update={
            "validation_model_mode": "live",
            "bedrock_validation_model_id": NOVA_LITE_MODEL_ID,
            **update,
        }
    )


def _key(
    kind: ValidationInputKind = ValidationInputKind.BRIEF,
    target: validations.Target = BASE_TARGET,
    policy: PolicyBundleRead | None = None,
    settings: Settings | None = None,
    day: date = DAY,
    asset: validations.AssetPin | None = None,
) -> str:
    return validations.reuse_key(
        kind,
        "" if asset is not None else target.text(kind),
        target,
        policy or _policy(),
        settings or _settings(),
        day,
        asset,
    )


# One case per part of the key. Language, channel and format have one member each today, so a
# raw value stands in for the next one.
CHANGES: dict[str, Callable[[], str]] = {
    "kind": lambda: _key(kind=ValidationInputKind.TEXT),
    "text": lambda: _key(target=replace(BASE_TARGET, prompt="Join a study for adults.")),
    "channel": lambda: _key(target=replace(BASE_TARGET, channel="INSTAGRAM")),  # type: ignore[arg-type]  # no second member yet
    "post_format": lambda: _key(target=replace(BASE_TARGET, post_format="STORY")),  # type: ignore[arg-type]  # no second member yet
    "language": lambda: _key(target=replace(BASE_TARGET, language="ES")),  # type: ignore[arg-type]  # no second member yet
    "enabled_languages": lambda: _key(
        settings=_settings(policy_supported_languages=(PolicyLanguage.EN, PolicyLanguage.ES))
    ),
    "policy_bundle id": lambda: _key(
        policy=_policy(bundle_id=UUID("00000000-0000-4000-8000-000000000003"))
    ),
    "policy_bundle version": lambda: _key(policy=_policy(version=2)),
    "study_snapshot id": lambda: _key(
        target=replace(BASE_TARGET, snapshot_id=UUID("00000000-0000-4000-8000-000000000004"))
    ),
    "study_snapshot version": lambda: _key(target=replace(BASE_TARGET, snapshot_version=2)),
    "judge model": lambda: _key(
        settings=_settings(bedrock_validation_model_id="mistral.mistral-large-3-675b-instruct")
    ),
    "judge_fallback model": lambda: _key(
        settings=_settings(bedrock_validation_fallback_model_id=CLAUDE_SONNET_4_6_MODEL_ID)
    ),
    "judge off": lambda: _key(settings=_settings(validation_model_mode="off")),
    # The model's "Check IRB" suggestions are stored in the run (NRC-67).
    "irb_model check": lambda: _key(settings=_settings(irb_model_check=True)),
    "day": lambda: _key(day=DAY + timedelta(days=1)),
    "retrieval max_hops": lambda: _key(settings=_settings(policy_retrieval_max_hops=2)),
    "retrieval max_nodes": lambda: _key(settings=_settings(policy_retrieval_max_nodes=100)),
    "retrieval top_k": lambda: _key(settings=_settings(policy_retrieval_top_k=3)),
    "retrieval max_statements": lambda: _key(
        settings=_settings(policy_retrieval_max_statements=10)
    ),
    # The worker also searches by vector when it has an embedder.
    "embedding mode": lambda: _key(settings=_settings(embedding_mode="live")),
    "embedding model": lambda: _key(
        settings=_settings(
            embedding_mode="live", bedrock_embedding_model_id="amazon.titan-embed-text-v2:0"
        )
    ),
}


@pytest.mark.parametrize("change", list(CHANGES))
def test_each_input_that_can_change_the_result_changes_the_key(change: str) -> None:
    assert CHANGES[change]() != _key()


def test_a_new_evaluation_or_prompt_version_changes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _key()
    monkeypatch.setattr(rules, "EVALUATION_VERSION", f"{rules.EVALUATION_VERSION}-next")
    evaluation = _key()
    monkeypatch.setattr(
        judging, "PROMPT_TEMPLATE_VERSION", f"{judging.PROMPT_TEMPLATE_VERSION}-next"
    )

    assert len({base, evaluation, _key()}) == 3


def test_every_part_of_the_key_has_a_test_above(monkeypatch: pytest.MonkeyPatch) -> None:
    # A new part added to reuse_key must get its own case in CHANGES (or the version test).
    seen: list[dict[str, Any]] = []
    real_dumps = json.dumps

    def capture(parts: dict[str, Any], **kwargs: Any) -> str:
        seen.append(parts)
        return real_dumps(parts, **kwargs)

    monkeypatch.setattr(json, "dumps", capture)
    _key()

    [parts] = seen
    tested = {name.split()[0] for name in CHANGES} | {
        "evaluation",
        "prompt",
        "judge",
        "retrieval",
        "embedding",
    }
    assert set(parts) <= tested
    # An image's parts are checked in the image section below; a text key has none of them.
    assert not {"asset", "ocr", "image_judge"} & set(parts)
    assert set(parts["retrieval"]) == {
        name.split()[1] for name in CHANGES if name.startswith("retrieval ")
    }


@pytest.mark.parametrize(
    "unrelated",
    [{"validation_model_timeout_seconds": 10}, {"bedrock_max_retries": 0}],
)
def test_settings_that_cannot_change_the_result_leave_the_key_alone(
    unrelated: dict[str, object],
) -> None:
    # Timeouts and client retries change whether a call succeeds, never what a stored result is.
    assert _key(settings=_settings(**unrelated)) == _key()


# ---- image validation (NRC-8): the key of an image run adds the exact asset and how it is read

ASSET = validations.AssetPin(
    asset_id=UUID("00000000-0000-4000-8000-0000000000a1"),
    checksum_sha256="a" * 64,
    s3_version_id="v1",
    authorization="RECORDED/permitted",
)


def _image_key(**update: Any) -> str:
    asset = update.pop("asset", ASSET)
    settings = _settings(
        **{
            "image_validation_mode": "live",
            "bedrock_image_model_id": MISTRAL_LARGE_3_MODEL_ID,
            **update,
        }
    )
    return _key(kind=ValidationInputKind.IMAGE, settings=settings, asset=asset)


IMAGE_CHANGES: dict[str, Callable[[], str]] = {
    "asset sha256": lambda: _image_key(asset=replace(ASSET, checksum_sha256="b" * 64)),
    "asset s3_version_id": lambda: _image_key(asset=replace(ASSET, s3_version_id="v2")),
    "asset no version": lambda: _image_key(asset=replace(ASSET, s3_version_id=None)),
    "asset authorization": lambda: _image_key(
        asset=replace(ASSET, authorization="EXPIRED/permitted")
    ),
    "asset generated": lambda: _image_key(asset=replace(ASSET, authorization=None)),
    # A PASS stored under a looser confidence threshold is never reused under a stricter one.
    "ocr min word confidence": lambda: _image_key(ocr_min_word_confidence=95.0),
    "image_judge model": lambda: _image_key(bedrock_image_model_id=CLAUDE_SONNET_4_6_MODEL_ID),
    "image_judge fallback": lambda: _image_key(
        bedrock_image_fallback_model_id=CLAUDE_SONNET_4_6_MODEL_ID
    ),
    "image_judge off": lambda: _key(
        kind=ValidationInputKind.IMAGE, settings=_settings(), asset=ASSET
    ),
    # The image's text goes through the text judge, so its model counts too.
    "judge model": lambda: _image_key(bedrock_validation_model_id=MISTRAL_LARGE_3_MODEL_ID),
    "judge_fallback model": lambda: _image_key(
        bedrock_validation_fallback_model_id=CLAUDE_SONNET_4_6_MODEL_ID
    ),
    "day": lambda: _key(
        kind=ValidationInputKind.IMAGE,
        settings=_settings(
            image_validation_mode="live", bedrock_image_model_id=MISTRAL_LARGE_3_MODEL_ID
        ),
        asset=ASSET,
        day=DAY + timedelta(days=1),
    ),
    "channel": lambda: _key(
        kind=ValidationInputKind.IMAGE,
        target=replace(BASE_TARGET, channel="INSTAGRAM"),  # type: ignore[arg-type]  # no second member yet
        settings=_settings(
            image_validation_mode="live", bedrock_image_model_id=MISTRAL_LARGE_3_MODEL_ID
        ),
        asset=ASSET,
    ),
}


@pytest.mark.parametrize("change", list(IMAGE_CHANGES))
def test_each_input_that_can_change_an_image_result_changes_its_key(change: str) -> None:
    assert IMAGE_CHANGES[change]() != _image_key()


def test_an_edited_or_overlaid_image_never_reuses_the_old_result() -> None:
    # A new asset row for changed pixels carries a new hash.
    edited = replace(
        ASSET,
        asset_id=UUID("00000000-0000-4000-8000-0000000000a2"),
        checksum_sha256="c" * 64,
    )

    assert _image_key(asset=edited) != _image_key()


def test_the_same_bytes_in_another_asset_row_give_the_same_key() -> None:
    copy = replace(ASSET, asset_id=UUID("00000000-0000-4000-8000-0000000000a3"))

    assert _image_key(asset=copy) == _image_key()


def test_an_image_key_differs_from_a_text_key_of_the_same_creative() -> None:
    assert _image_key() not in {_key(kind=kind) for kind in ValidationInputKind}


def test_a_new_ocr_or_image_prompt_version_changes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _image_key()
    monkeypatch.setattr(ocr_module, "TEXTRACT_ENGINE_VERSION", "textract-next")
    ocr = _image_key()
    monkeypatch.setattr(
        judging,
        "IMAGE_PROMPT_TEMPLATE_VERSION",
        f"{judging.IMAGE_PROMPT_TEMPLATE_VERSION}-next",
    )

    assert len({base, ocr, _image_key()}) == 3


def test_every_part_of_an_image_key_has_a_test_above(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    real_dumps = json.dumps

    def capture(parts: dict[str, Any], **kwargs: Any) -> str:
        seen.append(parts)
        return real_dumps(parts, **kwargs)

    monkeypatch.setattr(json, "dumps", capture)
    _image_key()

    [parts] = seen
    assert {"asset", "ocr", "image_judge"} <= set(parts)
    assert set(parts["asset"]) == {"sha256", "s3_version_id", "authorization"}
    assert set(parts["ocr"]) == {"engine", "min_word_confidence"}
    assert set(parts["image_judge"]) == {"model", "fallback", "prompt"}
    # The asset id is deliberately absent: equal bytes give an equal result.
    assert "asset_id" not in json.dumps(parts)


# ---- video validation (NRC-9): the key of a video run is the asset's pin and the pipeline version


def _video_key(**update: Any) -> str:
    asset = update.pop("asset", ASSET)
    target = update.pop("target", BASE_TARGET)
    policy = update.pop("policy", None)
    # Live, so the model and engine names in the key are the real ones; a test that wants another
    # mode says so.
    mode: dict[str, Any] = {
        "video_validation_mode": "live",
        "bedrock_video_model_id": PEGASUS_1_5_MODEL_ID,
    }
    return _key(
        kind=ValidationInputKind.VIDEO,
        target=target,
        policy=policy,
        settings=_settings(**{**mode, **update}),
        asset=asset,
    )


VIDEO_CHANGES: dict[str, Callable[[], str]] = {
    "asset sha256": lambda: _video_key(asset=replace(ASSET, checksum_sha256="b" * 64)),
    "asset s3_version_id": lambda: _video_key(asset=replace(ASSET, s3_version_id="v2")),
    "asset no version": lambda: _video_key(asset=replace(ASSET, s3_version_id=None)),
    "asset authorization": lambda: _video_key(
        asset=replace(ASSET, authorization="EXPIRED/permitted")
    ),
    "channel": lambda: _video_key(target=replace(BASE_TARGET, channel="INSTAGRAM")),  # type: ignore[arg-type]  # no second member yet
    "language": lambda: _video_key(target=replace(BASE_TARGET, language="ES")),  # type: ignore[arg-type]  # no second member yet
    "policy_bundle id": lambda: _video_key(
        policy=_policy(bundle_id=UUID("00000000-0000-4000-8000-000000000003"))
    ),
    "policy_bundle version": lambda: _video_key(policy=_policy(version=2)),
    "day": lambda: _key(
        kind=ValidationInputKind.VIDEO,
        settings=_settings(
            video_validation_mode="live", bedrock_video_model_id=PEGASUS_1_5_MODEL_ID
        ),
        asset=ASSET,
        day=DAY + timedelta(days=1),
    ),
    # What the video model is asked and how its answer is read.
    "video model": lambda: _video_key(bedrock_video_model_id="us.twelvelabs.pegasus-next-v1:0"),
    "video model max output tokens": lambda: _video_key(video_model_max_output_tokens=2000),
    # The languages the speech may be in: a PASS stored while Spanish was off is not reused once on.
    "speech languages": lambda: _video_key(
        policy_supported_languages=(PolicyLanguage.EN, PolicyLanguage.ES)
    ),
    # What decides whether the speech's language is confirmed.
    "language min words": lambda: _video_key(video_language_min_words=20),
    "language min mean confidence": lambda: _video_key(video_language_min_mean_confidence=0.95),
    "language low word confidence": lambda: _video_key(video_language_low_word_confidence=0.7),
    "language max low word share": lambda: _video_key(video_language_max_low_word_share=0.2),
    # How the frames are read.
    "keyframe interval": lambda: _video_key(video_keyframe_interval_ms=500),
    "keyframe max count": lambda: _video_key(video_keyframe_max_count=60),
    "frame long edge": lambda: _video_key(upload_video_max_long_edge=1280),
    "ocr min word confidence": lambda: _video_key(ocr_min_word_confidence=95.0),
    # What decides a disclosure's PASS: a PASS stored under looser values is never reused under
    # stricter ones, nor a demo result as an approved one.
    "disclosure min visible ms": lambda: _video_key(video_disclosure_min_visible_ms=5000),
    "disclosure min contrast": lambda: _video_key(video_disclosure_min_contrast=7.0),
    "disclosure min height fraction": lambda: _video_key(video_disclosure_min_height_fraction=0.05),
    "rule value source": lambda: _video_key(video_rule_value_source="approved"),
    # A simulated run is never reused as a live one.
    "simulator mode": lambda: _video_key(video_validation_mode="simulator"),
}


@pytest.mark.parametrize("change", list(VIDEO_CHANGES))
def test_each_input_that_can_change_a_video_result_changes_its_key(change: str) -> None:
    assert VIDEO_CHANGES[change]() != _video_key()


def test_a_new_video_pipeline_version_changes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _video_key()
    monkeypatch.setattr(
        validations, "VIDEO_PIPELINE_VERSION", f"{validations.VIDEO_PIPELINE_VERSION}-next"
    )

    assert _video_key() != base


def test_a_new_video_prompt_transcript_or_ocr_engine_version_changes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _video_key()
    monkeypatch.setattr(
        validations,
        "VIDEO_PROMPT_TEMPLATE_VERSION",
        f"{video_judging.VIDEO_PROMPT_TEMPLATE_VERSION}-next",
    )
    prompt = _video_key()
    monkeypatch.setattr(video_module, "TRANSCRIBE_ENGINE_VERSION", "transcribe-next")
    transcript = _video_key()
    monkeypatch.setattr(ocr_module, "TEXTRACT_ENGINE_VERSION", "textract-next")
    ocr = _video_key()

    assert len({base, prompt, transcript, ocr}) == 4


def test_the_video_pipeline_version_is_v5() -> None:
    assert validations.VIDEO_PIPELINE_VERSION == "video-pipeline-v5"


def test_the_same_bytes_in_another_asset_row_give_the_same_video_key() -> None:
    copy = replace(ASSET, asset_id=UUID("00000000-0000-4000-8000-0000000000a3"))

    assert _video_key(asset=copy) == _video_key()


def test_a_video_key_differs_from_an_image_key_of_the_same_asset() -> None:
    assert _video_key() != _image_key()


def test_every_part_of_a_video_key_has_a_test_above(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    real_dumps = json.dumps

    def capture(parts: dict[str, Any], **kwargs: Any) -> str:
        seen.append(parts)
        return real_dumps(parts, **kwargs)

    monkeypatch.setattr(json, "dumps", capture)
    _video_key()

    [parts] = seen
    assert set(parts["asset"]) == {"sha256", "s3_version_id", "authorization"}
    assert set(parts["video"]) == {
        "pipeline",
        "model",
        "max_output_tokens",
        "prompt",
        "transcript_engine",
        "speech_languages",
        "language_floor",
        "keyframe_interval_ms",
        "keyframe_max_count",
        "frame_long_edge_px",
        "ocr_engine",
        "ocr_min_word_confidence",
        "disclosure_min_visible_ms",
        "disclosure_min_contrast",
        "disclosure_min_height_fraction",
        "value_source",
    }
    assert parts["video"]["pipeline"] == validations.VIDEO_PIPELINE_VERSION
    assert parts["video"]["model"] == PEGASUS_1_5_MODEL_ID
    assert parts["video"]["prompt"] == video_judging.VIDEO_PROMPT_TEMPLATE_VERSION
    # No image reading or judging in a video's key, and no text.
    assert not {"ocr", "image_judge"} & set(parts)
    assert "asset_id" not in json.dumps(parts)


def test_an_image_key_has_no_video_part(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    real_dumps = json.dumps

    def capture(parts: dict[str, Any], **kwargs: Any) -> str:
        seen.append(parts)
        return real_dumps(parts, **kwargs)

    monkeypatch.setattr(json, "dumps", capture)
    _image_key()

    [parts] = seen
    assert "video" not in parts
