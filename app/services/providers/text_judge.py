"""Contract between text validation (NRC-7) and the LLM judge that checks text against rules.

No boto3 here: the API process imports this module (settings checks, the contract) but never the
Bedrock adapter, which the factory imports only for live mode. This step holds the transport only;
building the prompt and verifying the answer come in later steps.
"""

import json
import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.models.enums import SuggestionScope, ValidationInputKind
from app.schemas.common import MAX_PROMPT_CHARS
from app.schemas.validations import RuleResultValue
from app.services.providers.base import (
    ProviderConfigError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)

# Candidate models to evaluate, not a choice: Vishnu chooses after the evaluation (NRC-7 task
# file, _context/NRC-7-model-candidates.md). The Claude models are not callable in-region in
# us-east-1, so they use the US inference profile id.
NOVA_LITE_MODEL_ID: Final = "amazon.nova-lite-v1:0"
NOVA_PRO_MODEL_ID: Final = "amazon.nova-pro-v1:0"
CLAUDE_HAIKU_5_5_MODEL_ID: Final = "us.anthropic.claude-haiku-5-5"
CLAUDE_SONNET_5_5_MODEL_ID: Final = "us.anthropic.claude-sonnet-5-5"
# Callable now (US inference profile); the candidate fallback for Mistral (NRC-8 evaluation).
CLAUDE_SONNET_4_6_MODEL_ID: Final = "us.anthropic.claude-sonnet-4-6"
MISTRAL_LARGE_3_MODEL_ID: Final = "mistral.mistral-large-3-675b-instruct"
GPT_OSS_120B_MODEL_ID: Final = "openai.gpt-oss-120b-1:0"
SUPPORTED_BEDROCK_JUDGE_MODEL_IDS: Final = frozenset(
    {
        NOVA_LITE_MODEL_ID,
        NOVA_PRO_MODEL_ID,
        CLAUDE_HAIKU_5_5_MODEL_ID,
        CLAUDE_SONNET_5_5_MODEL_ID,
        CLAUDE_SONNET_4_6_MODEL_ID,
        MISTRAL_LARGE_3_MODEL_ID,
        GPT_OSS_120B_MODEL_ID,
    }
)

# Vision models the image judge may use: the shortlist of the NRC-8 evaluation (30 Nov 2026,
# _context/NRC-8-image-eval-2026-11-30.md). Extend after evaluating another one.
SUPPORTED_BEDROCK_IMAGE_MODEL_IDS: Final = frozenset(
    {MISTRAL_LARGE_3_MODEL_ID, CLAUDE_SONNET_4_6_MODEL_ID}
)

logger = logging.getLogger(__name__)

SIMULATED_JUDGE_MODEL_ID: Final = "simulator:judge-v1"
SIMULATED_IMAGE_JUDGE_MODEL_ID: Final = "simulator:image-judge-v1"
FAKE_RULE_ID: Final = "FAKE-01"
UNKNOWN_EVIDENCE_KEY: Final = "NOT-IN-CONTEXT"
_SIMULATED_PREFIX: Final = "SIMULATED: "
_WORD = re.compile(r"\w+")
_MAX_EXCERPT_CHARS: Final = 500
# Rules one judge call may cover: the answer schema allows no more, so a larger request could
# never verify. Callers check it before calling (no batching until a real corpus needs it).
MAX_RULES_PER_CALL: Final = 50
# Replacement options per flagged field (decided 3 Dec): the user picks one of them.
MAX_VARIANTS_PER_FIELD: Final = 3


class _AnswerModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JudgeFinding(_AnswerModel):
    # Code-point offsets into the text under review, end exclusive.
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    excerpt: str = Field(min_length=1, max_length=_MAX_EXCERPT_CHARS)
    suggested_correction: str | None = Field(default=None, max_length=500)


class JudgeRuleAnswer(_AnswerModel):
    rule_id: str = Field(min_length=1, max_length=40)
    # The four the prompt offers. NEEDS_REVIEW is a reviewer's state, so the model may not use it
    # (an answer with it is malformed).
    result: Literal[
        RuleResultValue.PASS,
        RuleResultValue.FAIL,
        RuleResultValue.NOT_APPLICABLE,
        RuleResultValue.UNABLE_TO_ASSESS,
    ]
    explanation: str = Field(min_length=1, max_length=1000)
    exception_node_key: str | None = None
    evidence_node_keys: list[str] = Field(default_factory=list, max_length=20)
    findings: list[JudgeFinding] = Field(default_factory=list, max_length=20)


class JudgeAnswer(_AnswerModel):
    """The JSON the model must answer with, exactly this shape.

    Nothing in it is trusted until a later step verifies it: rule ids against the request,
    evidence keys against the policy context, offsets and excerpts against the text.
    """

    results: list[JudgeRuleAnswer] = Field(min_length=1, max_length=MAX_RULES_PER_CALL)


class ImageFinding(_AnswerModel):
    """One offending part of an image. excerpt is visible text copied exactly (None for a picture
    or a layout problem); box is the model's estimate, [x0, y0, x1, y1] as fractions of the image,
    never trusted as exact (text boxes come from OCR)."""

    excerpt: str | None = Field(default=None, min_length=1, max_length=_MAX_EXCERPT_CHARS)
    box: list[float] | None = Field(default=None, max_length=4)
    suggested_correction: str | None = Field(default=None, max_length=500)


class ImageRuleAnswer(_AnswerModel):
    rule_id: str = Field(min_length=1, max_length=40)
    result: Literal[
        RuleResultValue.PASS,
        RuleResultValue.FAIL,
        RuleResultValue.NOT_APPLICABLE,
        RuleResultValue.UNABLE_TO_ASSESS,
    ]
    explanation: str = Field(min_length=1, max_length=1000)
    exception_node_key: str | None = None
    evidence_node_keys: list[str] = Field(default_factory=list, max_length=20)
    findings: list[ImageFinding] = Field(default_factory=list, max_length=20)


class ImageAnswer(_AnswerModel):
    """The JSON an image judge call must answer with (NRC-8); untrusted until
    app.services.image_judging verifies it."""

    results: list[ImageRuleAnswer] = Field(min_length=1, max_length=MAX_RULES_PER_CALL)


class SuggestAnswerItem(_AnswerModel):
    input_kind: ValidationInputKind
    # The whole new field text; its length is checked per field by the verifier.
    replacement: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    scope: SuggestionScope
    rule_ids: list[str] = Field(min_length=1, max_length=MAX_RULES_PER_CALL)
    rationale: str = Field(min_length=1, max_length=1000)


class SuggestAnswer(_AnswerModel):
    """The JSON a suggestion call must answer with (one-click text validation, NRC-7); untrusted
    until app.services.text_suggestions verifies it."""

    suggestions: list[SuggestAnswerItem] = Field(
        max_length=MAX_VARIANTS_PER_FIELD * len(ValidationInputKind)
    )


@dataclass(frozen=True, slots=True)
class SuggestField:
    # A flagged field of a suggestion request, for the simulator (the model reads `user`).
    input_kind: ValidationInputKind
    text: str
    failed_rule_ids: tuple[str, ...]
    excerpts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImageInput:
    # The image a vision call looks at, as stored (never re-encoded). format is a Converse image
    # format name.
    content: bytes
    format: Literal["png", "jpeg", "webp", "gif"]

    def __repr__(self) -> str:
        # Never the bytes: a request is logged and shown in test failures.
        return f"ImageInput(format={self.format!r}, bytes={len(self.content)})"


@dataclass(frozen=True, slots=True)
class JudgeRequest:
    system: str
    user: str
    # The rules the answer must cover.
    rule_ids: tuple[str, ...]
    # The text under review (the simulator reads it; the model gets it inside `user`).
    text: str
    max_output_tokens: int
    # A rewrite-suggestion call instead of a rule check; the simulator reads `suggest_fields`.
    # "image" is a vision rule check (NRC-8): `image` is set and the answer is an ImageAnswer.
    # "irb" asks for names that may need IRB review (NRC-67): no rules, a different answer shape.
    purpose: Literal["judge", "suggest", "image", "irb"] = "judge"
    suggest_fields: tuple[SuggestField, ...] = ()
    image: ImageInput | None = None


@dataclass(frozen=True, slots=True)
class JudgeReply:
    # The model's text exactly as returned, not parsed.
    raw: str
    model_id: str
    stop_reason: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    is_simulated: bool


class TextJudge(Protocol):
    """One judge model. Implementations hold no per-call state."""

    @property
    def model_id(self) -> str: ...

    @property
    def is_simulated(self) -> bool: ...

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        """The model's reply to one request. Raises a ProviderError subclass on failure."""
        ...


class FallbackTextJudge:
    """A judge with a second model for when the first can't be used.

    Falls back only on failures another try of the same model won't fix: a retired model, denied
    access or a refused request (ProviderConfigError, ProviderRejectedError). Throttling and
    timeouts stay the job's retries on the first model. The fallback's own errors propagate, so
    with both unusable the job ends as before (a run that needs review, never PASS). A reply
    carries the model that answered, and that is what gets stored. run_judge also asks the
    fallback once when the first model keeps giving answers that fail verification.
    """

    is_simulated = False

    def __init__(self, primary: TextJudge, fallback: TextJudge) -> None:
        if primary.model_id == fallback.model_id:
            raise ProviderConfigError("The fallback judge model must differ from the first")
        self.primary = primary
        self.fallback = fallback

    @property
    def model_id(self) -> str:
        # The configured first choice; each reply names the model that really answered.
        return self.primary.model_id

    def __repr__(self) -> str:
        return f"FallbackTextJudge({self.primary.model_id!r} -> {self.fallback.model_id!r})"

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        try:
            return await self.primary.judge(request)
        except (ProviderConfigError, ProviderRejectedError) as error:
            # Codes and model ids only: never the prompt, the text or the provider's message.
            logger.warning(
                "judge model %s unusable (%s), using fallback %s",
                self.primary.model_id,
                error.code,
                self.fallback.model_id,
            )
            return await self.fallback.judge(request)


class SimulatedJudgeScenario(StrEnum):
    PASS_ALL = "pass_all"  # noqa: S105  scenario name, not a credential
    FAIL_FIRST = "fail_first"
    MALFORMED = "malformed"
    FAKE_CITATION = "fake_citation"
    TIMEOUT = "timeout"
    THROTTLED = "throttled"


class SimulatedTextJudge:
    """SIMULATED judge for local runs and tests. Makes no network calls.

    Answers by scenario, never by reading the policy: it proves the plumbing and the failure
    handling, never judging quality. Every explanation starts with "SIMULATED: ".
    """

    is_simulated = True

    def __init__(
        self,
        scenario: SimulatedJudgeScenario = SimulatedJudgeScenario.PASS_ALL,
        model_id: str = SIMULATED_JUDGE_MODEL_ID,
    ) -> None:
        self.scenario = scenario
        self.model_id = model_id

    def __repr__(self) -> str:
        return f"SimulatedTextJudge(scenario={self.scenario.value!r})"

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        if not request.rule_ids and request.purpose not in ("suggest", "irb"):
            raise ProviderRejectedError("SIMULATED judge: the request names no rules")
        if request.purpose == "irb" and self.scenario not in (
            SimulatedJudgeScenario.TIMEOUT,
            SimulatedJudgeScenario.THROTTLED,
            SimulatedJudgeScenario.MALFORMED,
        ):
            return self._reply(_irb_answer(request, self.scenario), "end_turn")
        if request.purpose == "suggest" and self.scenario not in (
            SimulatedJudgeScenario.TIMEOUT,
            SimulatedJudgeScenario.THROTTLED,
            SimulatedJudgeScenario.MALFORMED,
        ):
            return self._reply(_suggest(request, self.scenario).model_dump_json(), "end_turn")
        if request.purpose == "image" and self.scenario in (
            SimulatedJudgeScenario.PASS_ALL,
            SimulatedJudgeScenario.FAIL_FIRST,
            SimulatedJudgeScenario.FAKE_CITATION,
        ):
            return self._reply(_image_answer(request, self.scenario).model_dump_json(), "end_turn")
        match self.scenario:
            case SimulatedJudgeScenario.TIMEOUT:
                raise ProviderUnavailableError("SIMULATED judge: the model could not be reached")
            case SimulatedJudgeScenario.THROTTLED:
                raise ProviderRateLimitedError("SIMULATED judge: the model is throttled")
            case SimulatedJudgeScenario.MALFORMED:
                # A reply cut off by the token limit.
                return self._reply('{"results": [{"rule_id": "', "max_tokens")
            case SimulatedJudgeScenario.FAIL_FIRST:
                answer = _fail_first(request)
            case SimulatedJudgeScenario.FAKE_CITATION:
                answer = _fake_citation(request)
            case SimulatedJudgeScenario.PASS_ALL:
                answer = JudgeAnswer(results=[_pass(rule_id) for rule_id in request.rule_ids])
        return self._reply(answer.model_dump_json(), "end_turn")

    def _reply(self, raw: str, stop_reason: str) -> JudgeReply:
        return JudgeReply(
            raw=raw,
            model_id=self.model_id,
            stop_reason=stop_reason,
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=True,
        )


def _pass(rule_id: str, evidence: list[str] | None = None) -> JudgeRuleAnswer:
    return JudgeRuleAnswer(
        rule_id=rule_id,
        result=RuleResultValue.PASS,
        explanation=f"{_SIMULATED_PREFIX}no problem found",
        evidence_node_keys=evidence or [],
    )


def _fail_first(request: JudgeRequest) -> JudgeAnswer:
    first, *rest = request.rule_ids
    word = _WORD.search(request.text)
    findings: list[JudgeFinding] = []
    if word is not None:
        # Offsets are code points (Python str indexes), not UTF-8 bytes or UTF-16 units.
        start, end = word.start(), min(word.end(), word.start() + _MAX_EXCERPT_CHARS)
        findings.append(JudgeFinding(start=start, end=end, excerpt=request.text[start:end]))
    failed = JudgeRuleAnswer(
        rule_id=first,
        result=RuleResultValue.FAIL,
        explanation=f"{_SIMULATED_PREFIX}the first word breaks this rule",
        findings=findings,
    )
    return JudgeAnswer(results=[failed, *(_pass(rule_id) for rule_id in rest)])


def _fake_citation(request: JudgeRequest) -> JudgeAnswer:
    # Cites evidence the policy context does not hold and answers for a rule nobody asked about.
    results = [_pass(rule_id, [UNKNOWN_EVIDENCE_KEY]) for rule_id in request.rule_ids]
    return JudgeAnswer(results=[*results, _pass(FAKE_RULE_ID)])


def _image_answer(request: JudgeRequest, scenario: SimulatedJudgeScenario) -> ImageAnswer:
    # Labelled like every simulated answer: it looks at nothing.
    results = [
        ImageRuleAnswer(
            rule_id=rule_id,
            result=RuleResultValue.PASS,
            explanation=f"{_SIMULATED_PREFIX}no problem found",
            evidence_node_keys=[UNKNOWN_EVIDENCE_KEY]
            if scenario is SimulatedJudgeScenario.FAKE_CITATION
            else [],
        )
        for rule_id in request.rule_ids
    ]
    if scenario is SimulatedJudgeScenario.FAIL_FIRST:
        results[0] = ImageRuleAnswer(
            rule_id=request.rule_ids[0],
            result=RuleResultValue.FAIL,
            explanation=f"{_SIMULATED_PREFIX}the image breaks this rule",
            findings=[ImageFinding(box=[0.1, 0.1, 0.5, 0.3])],
        )
    if scenario is SimulatedJudgeScenario.FAKE_CITATION:
        results.append(
            ImageRuleAnswer(
                rule_id=FAKE_RULE_ID,
                result=RuleResultValue.PASS,
                explanation=f"{_SIMULATED_PREFIX}no problem found",
            )
        )
    return ImageAnswer(results=results)


def _irb_answer(request: JudgeRequest, scenario: SimulatedJudgeScenario) -> str:
    # The IRB reading (NRC-67), by scenario like the rest: it never reads meaning. PASS_ALL names
    # nothing; FAIL_FIRST suggests the text's first word; FAKE_CITATION quotes words not in it.
    mentions: list[dict[str, object]] = []
    first = _WORD.search(request.text)
    if scenario is SimulatedJudgeScenario.FAIL_FIRST and first is not None:
        mentions.append(_irb_mention(first.start(), first.end(), first.group()))
    elif scenario is SimulatedJudgeScenario.FAKE_CITATION:
        mentions.append(_irb_mention(0, 15, "Not in the text"))
    return json.dumps({"mentions": mentions})


def _irb_mention(start: int, end: int, excerpt: str) -> dict[str, object]:
    return {
        "start": start,
        "end": end,
        "excerpt": excerpt,
        "kind": "MEDICATION",
        "reason": f"{_SIMULATED_PREFIX}looks like a medication name.",
    }


def _suggest(request: JudgeRequest, scenario: SimulatedJudgeScenario) -> SuggestAnswer:
    # Removes each flagged excerpt; a field failed for something missing gets a labelled note
    # instead (it still fails the code checks, so the verifier drops it). Two options per field.
    items = []
    for field in request.suggest_fields:
        text = field.text
        for excerpt in field.excerpts:
            text = text.replace(excerpt, "")
        text = " ".join(text.split())
        if not text or text == " ".join(field.text.split()):
            text = f"{field.text} [SIMULATED: add the missing wording]"
        items.append(
            SuggestAnswerItem(
                input_kind=field.input_kind,
                replacement=text,
                scope=SuggestionScope.FLAGGED_PART,
                rule_ids=list(field.failed_rule_ids),
                rationale=f"{_SIMULATED_PREFIX}removed the flagged wording",
            )
        )
        # A second, different option, so a local run shows the "pick one of several" view.
        items.append(
            items[-1].model_copy(
                update={
                    "replacement": f"{text} [SIMULATED: second option]",
                    "rationale": f"{_SIMULATED_PREFIX}the same fix with a note",
                }
            )
        )
    if scenario is SimulatedJudgeScenario.FAKE_CITATION and items:
        # Claims to fix a rule the field never failed.
        first = items[0]
        items[0] = first.model_copy(update={"rule_ids": [*first.rule_ids, FAKE_RULE_ID]})
    return SuggestAnswer(suggestions=items)


def judge_model_id(settings: Settings) -> str | None:
    # The model VALIDATION_MODEL_MODE will use; None when it is off.
    if settings.validation_model_mode == "off":
        return None
    if settings.validation_model_mode == "simulator":
        return SIMULATED_JUDGE_MODEL_ID
    return settings.bedrock_validation_model_id


def image_judge_model_id(settings: Settings) -> str | None:
    # The vision model IMAGE_VALIDATION_MODE will use; None when it is off.
    if settings.image_validation_mode == "off":
        return None
    if settings.image_validation_mode == "simulator":
        return SIMULATED_IMAGE_JUDGE_MODEL_ID
    return settings.bedrock_image_model_id


def _model_problems(
    model_id: str | None,
    fallback_id: str | None,
    model_name: str,
    fallback_name: str,
    supported: frozenset[str],
) -> list[str]:
    problems: list[str] = []
    if not model_id:
        return [f"missing {model_name}"]
    listed = ", ".join(sorted(supported))
    if model_id not in supported:
        problems.append(f"{model_name} is not a supported model (use one of: {listed})")
    if fallback_id is not None:
        if fallback_id not in supported:
            problems.append(f"{fallback_name} is not a supported model (use one of: {listed})")
        if fallback_id == model_id:
            problems.append(f"{fallback_name} must differ from {model_name}")
    return problems


def missing_live_judge_settings(settings: Settings) -> list[str]:
    # What live mode lacks for the judge and the suggestion step; messages name settings, never
    # values. Empty for the other modes.
    if settings.validation_model_mode != "live":
        return []
    problems = _model_problems(
        settings.bedrock_validation_model_id,
        settings.bedrock_validation_fallback_model_id,
        "BEDROCK_VALIDATION_MODEL_ID",
        "BEDROCK_VALIDATION_FALLBACK_MODEL_ID",
        SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    )
    if settings.bedrock_suggestion_model_id is not None:
        problems += _model_problems(
            settings.bedrock_suggestion_model_id,
            settings.bedrock_suggestion_fallback_model_id,
            "BEDROCK_SUGGESTION_MODEL_ID",
            "BEDROCK_SUGGESTION_FALLBACK_MODEL_ID",
            SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
        )
    elif settings.bedrock_suggestion_fallback_model_id is not None:
        problems.append("BEDROCK_SUGGESTION_FALLBACK_MODEL_ID needs BEDROCK_SUGGESTION_MODEL_ID")
    return problems


def missing_live_image_settings(settings: Settings) -> list[str]:
    # What IMAGE_VALIDATION_MODE=live lacks: a vision model from the evaluated shortlist, and the
    # live text judge (the image's text goes through the text rules). Empty for other modes.
    if settings.image_validation_mode != "live":
        return []
    problems = _model_problems(
        settings.bedrock_image_model_id,
        settings.bedrock_image_fallback_model_id,
        "BEDROCK_IMAGE_MODEL_ID",
        "BEDROCK_IMAGE_FALLBACK_MODEL_ID",
        SUPPORTED_BEDROCK_IMAGE_MODEL_IDS,
    )
    if settings.validation_model_mode != "live":
        problems.append("IMAGE_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live")
    return problems


def judge_call_budget_seconds(settings: Settings) -> float:
    # The longest one judge call may take. The client makes one attempt (the job owns retries),
    # but botocore's timeouts are per connection and per socket read, so the adapter enforces
    # this bound on the whole call itself.
    return settings.validation_model_timeout_seconds


def text_judge_from_settings(settings: Settings) -> TextJudge | None:
    """The judge for VALIDATION_MODEL_MODE; None when it is off (no model judge).

    Raises:
        ProviderConfigError: live mode lacks a setting. It never falls back to the simulator.
    """
    if settings.validation_model_mode == "off":
        return None
    if settings.validation_model_mode == "simulator":
        return SimulatedTextJudge()
    problems = missing_live_judge_settings(settings)
    if problems:
        raise ProviderConfigError(f"The live text judge is not configured: {'; '.join(problems)}")
    return _live_judge(
        settings,
        settings.bedrock_validation_model_id,
        settings.bedrock_validation_fallback_model_id,
    )


def image_judge_from_settings(settings: Settings) -> TextJudge | None:
    """The vision judge for IMAGE_VALIDATION_MODE; None when it is off.

    Raises:
        ProviderConfigError: live mode lacks a setting. It never falls back to the simulator.
    """
    if settings.image_validation_mode == "off":
        return None
    if settings.image_validation_mode == "simulator":
        return SimulatedTextJudge(model_id=SIMULATED_IMAGE_JUDGE_MODEL_ID)
    problems = missing_live_image_settings(settings)
    if problems:
        raise ProviderConfigError(f"The live image judge is not configured: {'; '.join(problems)}")
    return _live_judge(
        settings, settings.bedrock_image_model_id, settings.bedrock_image_fallback_model_id
    )


def suggestion_judge_from_settings(settings: Settings) -> TextJudge | None:
    """The judge for the rewrite-suggestion step: its own model when BEDROCK_SUGGESTION_MODEL_ID
    is set, else the text judge's (fallback included), so the two can move apart later without
    a code change.

    Raises:
        ProviderConfigError: live mode lacks a setting. It never falls back to the simulator.
    """
    own = settings.bedrock_suggestion_model_id
    if settings.validation_model_mode != "live" or own is None:
        return text_judge_from_settings(settings)
    problems = missing_live_judge_settings(settings)
    if problems:
        raise ProviderConfigError(f"The live text judge is not configured: {'; '.join(problems)}")
    return _live_judge(settings, own, settings.bedrock_suggestion_fallback_model_id)


def _live_judge(settings: Settings, model_id: str | None, fallback_id: str | None) -> TextJudge:
    # Imported here so the API process never loads boto3 or the adapter.
    from app.services.providers.bedrock_judge import BedrockTextJudge

    if not model_id:
        raise ProviderConfigError("The Bedrock judge is not configured; missing model id")
    primary = BedrockTextJudge.for_model(settings, model_id)
    if fallback_id is None:
        return primary
    return FallbackTextJudge(primary, BedrockTextJudge.for_model(settings, fallback_id))
