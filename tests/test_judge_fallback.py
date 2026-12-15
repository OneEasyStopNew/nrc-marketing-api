# A second model for the judge steps (NRC-8): when it is used, when it is not, what gets stored,
# and what live mode refuses at start. No network.

import json
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.models import ValidationRun
from app.models.enums import JudgeFailure, Severity, ValidationInputKind
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import Finding, RuleResult, RuleResultValue, SourceReference
from app.services import judging, text_suggestions
from app.services.judging import JudgeContext, JudgedRule
from app.services.providers.base import (
    ProviderConfigError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.bedrock_judge import BedrockTextJudge
from app.services.providers.text_judge import (
    CLAUDE_SONNET_4_6_MODEL_ID,
    MISTRAL_LARGE_3_MODEL_ID,
    NOVA_LITE_MODEL_ID,
    SIMULATED_IMAGE_JUDGE_MODEL_ID,
    FallbackTextJudge,
    JudgeAnswer,
    JudgeReply,
    JudgeRequest,
    JudgeRuleAnswer,
    SimulatedTextJudge,
    image_judge_model_id,
    missing_live_image_settings,
    missing_live_judge_settings,
    suggestion_judge_from_settings,
    text_judge_from_settings,
)
from scripts.seed_demo import SYNTHETIC_FACTS

TEXT = "Guaranteed relief for adults in a research study."
FACTS = StudyFacts.model_validate(SYNTHETIC_FACTS)
CONTEXT = JudgeContext(
    rules=(
        JudgedRule("REC-01", "REC-01", "No efficacy claims", "Never say the treatment works."),
        JudgedRule("REC-04", "REC-04", "No guarantees", "Never promise an outcome."),
    ),
    evidence={"CL-FDA-1": "Do not claim safety or efficacy.", "CL-FDA-4": "No guarantees."},
)


def valid_answer() -> str:
    results = [
        JudgeRuleAnswer(rule_id=rule_id, result=RuleResultValue.PASS, explanation="ok")
        for rule_id in ("REC-01", "REC-04")
    ]
    return JudgeAnswer(results=results).model_dump_json()


def suggestion_answer() -> str:
    item = {
        "input_kind": "text",
        "replacement": "Join our study.",
        "scope": "FLAGGED_PART",
        "rule_ids": ["REC-04"],
        "rationale": "Removed the promise.",
    }
    return json.dumps({"suggestions": [item]})


def _field() -> text_suggestions._Field:
    results = [
        RuleResult(rule_id="REC-04", rule_version=1, mandatory=True, result=RuleResultValue.FAIL)
    ]
    finding = Finding(
        rule_id="REC-04",
        rule_version=1,
        severity=Severity.CRITICAL,
        explanation="x",
        source=SourceReference(source_id="s", clause="c"),
        offending_excerpt="Guaranteed",
        needs_human_decision=False,
    )
    run = ValidationRun(id=uuid4(), reuse_key="k1")
    return text_suggestions._Field(
        ValidationInputKind.TEXT, "Guaranteed relief. Join our study.", run, results, [finding]
    )


PRIMARY = MISTRAL_LARGE_3_MODEL_ID
FALLBACK = CLAUDE_SONNET_4_6_MODEL_ID
INVALID = "not json"
REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://x:x@localhost/x",
    "worker_database_url": "postgresql+asyncpg://x:x@localhost/x",
    "cognito_region": "us-east-1",
    "cognito_user_pool_id": "us-east-1_test",
    "cognito_client_ids": "client",
    "required_scope": "nrc/api",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


class ScriptedJudge:
    # Answers from a list, in order: a reply's text, or an error to raise.

    is_simulated = False

    def __init__(self, model_id: str, outcomes: list[str | ProviderError]) -> None:
        self.model_id = model_id
        self._outcomes = outcomes
        self.calls = 0

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, ProviderError):
            raise outcome
        return JudgeReply(
            raw=outcome,
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=False,
        )


def _request() -> JudgeRequest:
    return judging.build_request(
        TEXT, ValidationInputKind.TEXT, CONTEXT, max_output_tokens=1000, facts=FACTS
    )


async def _run(judge: Any, attempts: int = 2) -> judging.Judgement:
    return await judging.run_judge(
        judge,
        TEXT,
        CONTEXT,
        kind=ValidationInputKind.TEXT,
        facts=FACTS,
        max_output_tokens=1000,
        max_attempts=attempts,
    )


# ---- the wrapper: when the second model is used


async def test_the_first_model_answers_when_it_can() -> None:
    primary = ScriptedJudge(PRIMARY, ["ok"])
    fallback = ScriptedJudge(FALLBACK, [])

    reply = await FallbackTextJudge(primary, fallback).judge(_request())

    assert (reply.model_id, fallback.calls) == (PRIMARY, 0)


@pytest.mark.parametrize(
    "error",
    [
        ProviderConfigError("Bedrock judge model m failed (AccessDeniedException)"),
        ProviderRejectedError("Bedrock judge model m failed (ValidationException)"),
    ],
)
async def test_a_retired_denied_or_refused_model_falls_back(error: ProviderError) -> None:
    primary = ScriptedJudge(PRIMARY, [error])
    fallback = ScriptedJudge(FALLBACK, ["from the fallback"])

    reply = await FallbackTextJudge(primary, fallback).judge(_request())

    assert (reply.raw, reply.model_id) == ("from the fallback", FALLBACK)


@pytest.mark.parametrize(
    "error",
    [
        ProviderRateLimitedError("throttled"),
        ProviderUnavailableError("timed out"),
    ],
)
async def test_throttling_and_timeouts_are_the_jobs_retries_not_a_reason_to_switch(
    error: ProviderError,
) -> None:
    primary = ScriptedJudge(PRIMARY, [error])
    fallback = ScriptedJudge(FALLBACK, ["unused"])

    with pytest.raises(type(error), match=str(error)):
        await FallbackTextJudge(primary, fallback).judge(_request())

    assert fallback.calls == 0


async def test_with_both_models_unusable_the_error_reaches_the_job() -> None:
    primary = ScriptedJudge(PRIMARY, [ProviderConfigError("denied")])
    fallback = ScriptedJudge(FALLBACK, [ProviderConfigError("denied too")])

    with pytest.raises(ProviderConfigError, match="denied too"):
        await FallbackTextJudge(primary, fallback).judge(_request())


def test_the_fallback_must_be_another_model() -> None:
    with pytest.raises(ProviderConfigError, match="must differ"):
        FallbackTextJudge(ScriptedJudge(PRIMARY, []), ScriptedJudge(PRIMARY, []))


# ---- run_judge: a model that keeps failing verification, and what is stored


async def test_a_judge_without_a_fallback_stores_the_model_that_replied() -> None:
    judgement = await _run(ScriptedJudge(PRIMARY, [valid_answer()]))

    assert (judgement.model_id, judgement.attempts, judgement.failure) == (PRIMARY, 1, None)


async def test_invalid_answers_from_the_first_model_get_one_try_on_the_fallback() -> None:
    primary = ScriptedJudge(PRIMARY, [INVALID, INVALID])
    fallback = ScriptedJudge(FALLBACK, [valid_answer()])

    judgement = await _run(FallbackTextJudge(primary, fallback))

    assert judgement.failure is None
    assert judgement.model_id == FALLBACK
    assert judgement.attempts == 3
    assert (primary.calls, fallback.calls) == (2, 1)


async def test_a_valid_second_answer_from_the_first_model_never_asks_the_fallback() -> None:
    primary = ScriptedJudge(PRIMARY, [INVALID, valid_answer()])
    fallback = ScriptedJudge(FALLBACK, [])

    judgement = await _run(FallbackTextJudge(primary, fallback))

    assert (judgement.model_id, judgement.attempts, fallback.calls) == (PRIMARY, 2, 0)


async def test_when_the_fallback_is_invalid_too_the_run_has_no_answers_never_a_pass() -> None:
    primary = ScriptedJudge(PRIMARY, [INVALID, INVALID])
    fallback = ScriptedJudge(FALLBACK, [INVALID])

    judgement = await _run(FallbackTextJudge(primary, fallback))

    assert judgement.answers is None
    assert judgement.failure is JudgeFailure.MALFORMED
    assert judgement.attempts == 3


async def test_a_fallback_that_already_answered_invalidly_is_not_asked_again() -> None:
    # The first model is denied, so every call already went to the fallback.
    denied = ProviderConfigError("denied")
    primary = ScriptedJudge(PRIMARY, [denied, denied])
    fallback = ScriptedJudge(FALLBACK, [INVALID, INVALID])

    judgement = await _run(FallbackTextJudge(primary, fallback))

    assert judgement.answers is None
    assert (judgement.attempts, fallback.calls) == (2, 2)


async def test_a_pass_from_the_fallback_is_checked_like_any_other_answer() -> None:
    # The fallback cites evidence the context doesn't hold: still invalid, still no answers.
    bad = valid_answer().replace('"evidence_node_keys":[]', '"evidence_node_keys":["NOPE"]')
    primary = ScriptedJudge(PRIMARY, [INVALID, INVALID])
    fallback = ScriptedJudge(FALLBACK, [bad])

    judgement = await _run(FallbackTextJudge(primary, fallback))

    assert judgement.answers is None
    assert judgement.failure in {JudgeFailure.UNKNOWN_EVIDENCE, JudgeFailure.MALFORMED}


# ---- the suggestion step


async def test_suggestions_get_one_try_on_the_fallback_and_record_who_answered() -> None:
    primary = ScriptedJudge(PRIMARY, [INVALID, INVALID])
    fallback = ScriptedJudge(FALLBACK, [suggestion_answer()])

    answer, attempts, answered_by = await text_suggestions.ask(
        FallbackTextJudge(primary, fallback), _request(), [_field()], max_attempts=2
    )

    assert answer is not None
    assert (attempts, answered_by) == (3, FALLBACK)


async def test_suggestions_without_a_fallback_stop_after_their_attempts() -> None:
    primary = ScriptedJudge(PRIMARY, [INVALID, INVALID])

    answer, attempts, answered_by = await text_suggestions.ask(
        primary, _request(), [_field()], max_attempts=2
    )

    assert (answer, attempts, answered_by) == (None, 2, PRIMARY)


def test_the_suggestion_reuse_key_covers_both_models() -> None:
    fields = [_field()]
    plain = text_suggestions._configured_models(ScriptedJudge(PRIMARY, []))
    both = text_suggestions._configured_models(
        FallbackTextJudge(ScriptedJudge(PRIMARY, []), ScriptedJudge(FALLBACK, []))
    )

    assert plain != both
    assert text_suggestions.reuse_key(fields, plain) != text_suggestions.reuse_key(fields, both)


# ---- settings: what live mode refuses at start


def _live(**overrides: Any) -> Settings:
    return _settings(validation_model_mode="live", bedrock_validation_model_id=PRIMARY, **overrides)


def test_a_valid_fallback_is_accepted_and_builds_the_wrapper() -> None:
    settings = _live(bedrock_validation_fallback_model_id=FALLBACK)

    judge = text_judge_from_settings(settings)

    assert missing_live_judge_settings(settings) == []
    assert isinstance(judge, FallbackTextJudge)
    assert (judge.primary.model_id, judge.fallback.model_id) == (PRIMARY, FALLBACK)
    assert isinstance(judge.fallback, BedrockTextJudge)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"bedrock_validation_fallback_model_id": PRIMARY}, "must differ"),
        ({"bedrock_validation_fallback_model_id": "amazon.nova-micro-v1:0"}, "not a supported"),
        ({"bedrock_suggestion_fallback_model_id": FALLBACK}, "needs BEDROCK_SUGGESTION_MODEL_ID"),
        (
            {
                "bedrock_suggestion_model_id": NOVA_LITE_MODEL_ID,
                "bedrock_suggestion_fallback_model_id": NOVA_LITE_MODEL_ID,
            },
            "must differ",
        ),
        ({"bedrock_suggestion_model_id": "amazon.nova-micro-v1:0"}, "not a supported"),
    ],
)
def test_live_mode_refuses_a_bad_fallback_or_suggestion_model(
    overrides: dict[str, str], expected: str
) -> None:
    settings = _live(**overrides)

    [problem] = missing_live_judge_settings(settings)
    assert expected in problem
    with pytest.raises(ProviderConfigError, match=expected):
        text_judge_from_settings(settings)


def test_the_suggestion_step_uses_the_text_judges_models_unless_it_has_its_own() -> None:
    shared = suggestion_judge_from_settings(_live(bedrock_validation_fallback_model_id=FALLBACK))
    own = suggestion_judge_from_settings(
        _live(
            bedrock_suggestion_model_id=CLAUDE_SONNET_4_6_MODEL_ID,
            bedrock_suggestion_fallback_model_id=PRIMARY,
        )
    )

    assert isinstance(shared, FallbackTextJudge)
    assert shared.primary.model_id == PRIMARY
    assert isinstance(own, FallbackTextJudge)
    assert (own.primary.model_id, own.fallback.model_id) == (CLAUDE_SONNET_4_6_MODEL_ID, PRIMARY)


def test_the_suggestion_step_follows_the_simulator_and_off_modes() -> None:
    assert suggestion_judge_from_settings(_settings()) is None
    assert isinstance(
        suggestion_judge_from_settings(
            _settings(validation_model_mode="simulator", app_env="local")
        ),
        SimulatedTextJudge,
    )


def test_the_suggestion_step_refuses_a_bad_own_model_at_build() -> None:
    settings = _live(bedrock_suggestion_model_id="amazon.nova-micro-v1:0")

    with pytest.raises(ProviderConfigError, match="not a supported"):
        suggestion_judge_from_settings(settings)


# ---- the image model's settings


def test_image_mode_is_off_by_default_and_names_no_model() -> None:
    settings = _settings()

    assert settings.image_validation_mode == "off"
    assert image_judge_model_id(settings) is None
    assert missing_live_image_settings(settings) == []


def test_the_image_simulator_is_refused_in_production() -> None:
    with pytest.raises(ValueError, match="IMAGE_VALIDATION_MODE=simulator cannot be used"):
        _settings(image_validation_mode="simulator")


def test_the_image_model_follows_its_mode() -> None:
    assert (
        image_judge_model_id(_settings(image_validation_mode="simulator", app_env="local"))
        == SIMULATED_IMAGE_JUDGE_MODEL_ID
    )
    assert (
        image_judge_model_id(
            _settings(image_validation_mode="live", bedrock_image_model_id=PRIMARY)
        )
        == PRIMARY
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "missing BEDROCK_IMAGE_MODEL_ID"),
        ({"bedrock_image_model_id": NOVA_LITE_MODEL_ID}, "not a supported model"),
        (
            {"bedrock_image_model_id": PRIMARY, "bedrock_image_fallback_model_id": PRIMARY},
            "must differ",
        ),
        (
            {
                "bedrock_image_model_id": PRIMARY,
                "bedrock_image_fallback_model_id": NOVA_LITE_MODEL_ID,
            },
            "not a supported model",
        ),
    ],
)
def test_live_image_mode_lists_what_it_lacks(overrides: dict[str, str], expected: str) -> None:
    settings = _settings(
        image_validation_mode="live",
        validation_model_mode="live",
        bedrock_validation_model_id=PRIMARY,
        **overrides,
    )

    [problem] = missing_live_image_settings(settings)
    assert expected in problem


def test_live_image_mode_needs_the_live_text_judge() -> None:
    settings = _settings(image_validation_mode="live", bedrock_image_model_id=PRIMARY)

    assert missing_live_image_settings(settings) == [
        "IMAGE_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live"
    ]


def test_a_complete_live_image_setup_has_nothing_missing() -> None:
    settings = _settings(
        image_validation_mode="live",
        validation_model_mode="live",
        bedrock_validation_model_id=PRIMARY,
        bedrock_image_model_id=PRIMARY,
        bedrock_image_fallback_model_id=FALLBACK,
    )

    assert missing_live_image_settings(settings) == []


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("image_validation_max_active_jobs_per_tenant", 0),
        ("image_validation_max_active_jobs_per_tenant", 51),
        ("image_read_timeout_seconds", 0),
        ("image_read_timeout_seconds", 121),
    ],
)
def test_the_image_limit_is_bounded(field: str, bad: int) -> None:
    with pytest.raises(ValueError, match=field):
        _settings(**{field: bad})
