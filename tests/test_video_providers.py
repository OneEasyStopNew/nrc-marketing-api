# The video providers' settings (NRC-9): the live start-up checks, the factories and the
# simulators. No network: building a boto3 client needs no credentials and makes no call.

from typing import Any

import pytest

from app.core.config import Settings
from app.services.providers.base import ProviderConfigError
from app.services.providers.pegasus import PegasusVideoJudge
from app.services.providers.transcribe import AwsTranscriber
from app.services.providers.video import (
    PEGASUS_1_5_MODEL_ID,
    SIMULATED_TRANSCRIBE_ENGINE_VERSION,
    SIMULATED_VIDEO_JUDGE_MODEL_ID,
    SUPPORTED_BEDROCK_VIDEO_MODEL_IDS,
    TRANSCRIBE_ENGINE_VERSION,
    VideoLocation,
    missing_live_video_settings,
    transcribe_engine_version_for,
    transcriber_from_settings,
    video_judge_from_settings,
    video_judge_model_id,
)
from app.services.providers.video_simulator import (
    SIMULATED_TRANSCRIPT_TEXT,
    SimulatedTranscriber,
    SimulatedVideoJudge,
)

REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://x:x@localhost/x",
    "cognito_region": "us-east-1",
    "cognito_user_pool_id": "us-east-1_test",
    "cognito_client_ids": "client",
    "required_scope": "nrc/api",
    # Not whatever the machine's environment sets: each test names what it needs.
    "aws_s3_bucket": None,
    "validation_model_mode": "off",
    "bedrock_video_model_id": None,
}
VIDEO = VideoLocation("nrc-test-media", "uploads/a.mp4", "v1", "123456789012")


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def _live(**overrides: Any) -> Settings:
    complete: dict[str, Any] = {
        "video_validation_mode": "live",
        "bedrock_video_model_id": PEGASUS_1_5_MODEL_ID,
        "aws_s3_bucket": "nrc-test-media",
        "validation_model_mode": "live",
        "bedrock_validation_model_id": "us.anthropic.claude-sonnet-4-6",
    }
    return _settings(**{**complete, **overrides})


# ---- live start-up checks


@pytest.mark.parametrize("mode", ["off", "simulator"])
def test_only_live_mode_has_requirements(mode: str) -> None:
    assert missing_live_video_settings(_settings(app_env="local", video_validation_mode=mode)) == []


def test_a_complete_live_setup_has_nothing_missing() -> None:
    assert missing_live_video_settings(_live()) == []


def test_the_defaults_pass_the_live_checks_once_the_required_items_are_set() -> None:
    # Only what live mode must be given is set; every other value is the default.
    settings = _live()

    assert settings.video_transcribe_timeout_seconds == 300
    assert settings.video_model_timeout_seconds == 45
    assert missing_live_video_settings(settings) == []


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"bedrock_video_model_id": None}, "missing BEDROCK_VIDEO_MODEL_ID"),
        ({"bedrock_video_model_id": ""}, "missing BEDROCK_VIDEO_MODEL_ID"),
        ({"aws_s3_bucket": None}, "VIDEO_VALIDATION_MODE=live needs AWS_S3_BUCKET"),
        ({"aws_s3_bucket": ""}, "VIDEO_VALIDATION_MODE=live needs AWS_S3_BUCKET"),
        (
            {"validation_model_mode": "off"},
            "VIDEO_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live",
        ),
        (
            {"validation_model_mode": "simulator", "app_env": "local"},
            "VIDEO_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live",
        ),
    ],
)
def test_each_missing_item_is_one_problem_naming_only_the_variable(
    overrides: dict[str, Any], problem: str
) -> None:
    assert missing_live_video_settings(_live(**overrides)) == [problem]


def test_an_unsupported_model_is_named_with_the_supported_ones() -> None:
    [problem] = missing_live_video_settings(_live(bedrock_video_model_id="amazon.nova-pro-v1:0"))

    assert problem.startswith("BEDROCK_VIDEO_MODEL_ID is not a supported model")
    assert PEGASUS_1_5_MODEL_ID in problem
    # The configured value is not repeated back.
    assert "nova" not in problem


def test_live_with_nothing_configured_lists_every_missing_item() -> None:
    problems = missing_live_video_settings(_settings(video_validation_mode="live"))

    assert problems == [
        "missing BEDROCK_VIDEO_MODEL_ID",
        "VIDEO_VALIDATION_MODE=live needs AWS_S3_BUCKET",
        "VIDEO_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live",
    ]


def test_the_supported_video_models_are_the_ones_the_pegasus_adapter_prices() -> None:
    assert {PEGASUS_1_5_MODEL_ID} == SUPPORTED_BEDROCK_VIDEO_MODEL_IDS


# ---- the factories


def test_both_factories_return_nothing_when_video_validation_is_off() -> None:
    settings = _settings()

    assert video_judge_from_settings(settings) is None
    assert transcriber_from_settings(settings) is None
    assert video_judge_model_id(settings) is None
    assert transcribe_engine_version_for(settings) is None


def test_simulator_mode_builds_the_labelled_simulators() -> None:
    settings = _settings(app_env="local", video_validation_mode="simulator")

    assert isinstance(video_judge_from_settings(settings), SimulatedVideoJudge)
    assert isinstance(transcriber_from_settings(settings), SimulatedTranscriber)
    assert video_judge_model_id(settings) == SIMULATED_VIDEO_JUDGE_MODEL_ID
    assert transcribe_engine_version_for(settings) == SIMULATED_TRANSCRIBE_ENGINE_VERSION


def test_live_mode_builds_the_real_adapters_with_the_registration_live_builds() -> None:
    settings = _live()

    judge = video_judge_from_settings(settings)
    transcriber = transcriber_from_settings(settings)

    assert isinstance(judge, PegasusVideoJudge)
    assert judge.model_id == PEGASUS_1_5_MODEL_ID
    assert isinstance(transcriber, AwsTranscriber)
    assert video_judge_model_id(settings) == PEGASUS_1_5_MODEL_ID
    assert transcribe_engine_version_for(settings) == TRANSCRIBE_ENGINE_VERSION


def test_a_live_pegasus_client_makes_one_attempt_and_has_timeouts() -> None:
    judge = video_judge_from_settings(_live(video_model_timeout_seconds=42))

    assert isinstance(judge, PegasusVideoJudge)
    config: Any = judge._bedrock.meta.config
    assert config.retries["total_max_attempts"] == 1
    assert config.read_timeout == 42
    assert config.connect_timeout == 10


def test_a_live_transcribe_client_makes_one_attempt() -> None:
    transcriber = transcriber_from_settings(_live())

    assert isinstance(transcriber, AwsTranscriber)
    config: Any = transcriber._transcribe.meta.config
    assert config.retries["total_max_attempts"] == 1
    assert config.read_timeout == 5


def test_incomplete_live_mode_refuses_both_factories_and_never_uses_the_simulator() -> None:
    settings = _settings(video_validation_mode="live")

    with pytest.raises(ProviderConfigError, match="BEDROCK_VIDEO_MODEL_ID"):
        video_judge_from_settings(settings)
    with pytest.raises(ProviderConfigError, match="AWS_S3_BUCKET"):
        transcriber_from_settings(settings)


# ---- the simulators


async def test_the_simulated_transcriber_polls_once_so_a_local_run_renews_its_lease() -> None:
    waits = 0

    async def on_wait() -> None:
        nonlocal waits
        waits += 1

    await SimulatedTranscriber().transcribe(VIDEO, "token", on_wait=on_wait)

    assert waits == 1


async def test_the_simulated_transcriber_is_labelled_and_deterministic() -> None:
    transcriber = SimulatedTranscriber()

    first = await transcriber.transcribe(VIDEO, "token")
    second = await transcriber.transcribe(VIDEO, "token")

    assert first == second
    assert first.engine_version == "simulator:transcribe-v1"
    assert first.text == SIMULATED_TRANSCRIPT_TEXT
    assert transcriber.is_simulated
    assert [word.text for word in first.words] == SIMULATED_TRANSCRIPT_TEXT.split()
    assert all(a.end_ms <= b.start_ms for a, b in zip(first.words, first.words[1:], strict=False))
    assert first.languages == frozenset({"en"})


def test_the_simulators_are_refused_in_production() -> None:
    with pytest.raises(ValueError, match="VIDEO_VALIDATION_MODE=simulator cannot be used"):
        _settings(video_validation_mode="simulator")
