"""The cross-media component queues a job instead of judging in the request (NRC-40), and the
job's target and reuse key. No database: the admission and the job lookup are SIMULATED, the
code checks are a fixed answer, and the session only answers the media runs' query.
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ValidationBudgetError, ValidationLimitError
from app.models import Job, ValidationRun
from app.models.enums import (
    Channel,
    ExecutionState,
    Language,
    Outcome,
    PostFormat,
    ValidationInputKind,
)
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.policy_context import PolicyContextProvider
from app.services.providers.text_judge import NOVA_LITE_MODEL_ID
from app.services.validation_only import components, job_admission
from app.services.validation_only.components import (
    CROSS_MEDIA_NO_TEXT_DETAIL,
    CROSS_MEDIA_WAITS_ON,
    CrossMediaValidator,
)
from app.services.validation_only.cross_media_keys import (
    STATEMENT_PREAMBLE,
    cross_media_reuse_key,
    cross_media_statement,
    cross_media_target,
)
from app.services.validation_only.job_admission import Admitted
from app.services.validation_only.media_checks import IMAGE_WAITS_ON
from app.services.validation_only.ports import ComponentResult, MediaInput, ValidationSubject
from app.services.validations import CROSS_MEDIA_JOB_KIND, StoredOcr, StoredResult
from scripts.seed_demo import DEMO_POLICY_NAME, SYNTHETIC_FACTS, demo_policy_rules

TEXT = ValidationInputKind.TEXT
CAPTION = "Adults aged 18 to 75 may join a research study."
IMAGE_TEXT = "Ask the study team about it."
POLICY = PolicyBundleRead(
    policy_bundle_id=uuid4(),
    version=1,
    name=DEMO_POLICY_NAME,
    source_ref="synthetic:test",
    is_synthetic=True,
    approved_by="synthetic-fixture",
    approved_at=datetime(2026, 11, 1, tzinfo=UTC),
    rules=[PolicyRule.model_validate(rule) for rule in demo_policy_rules()],
)
JOB_ID = UUID("00000000-0000-4000-8000-0000000000aa")


@dataclass(frozen=True, slots=True)
class StoredRuns:
    # SIMULATED session: answers the media runs' query with the given runs.
    runs: tuple[ValidationRun, ...] = ()

    async def scalars(self, statement: object) -> tuple[ValidationRun, ...]:
        return self.runs


def _subject(
    *, caption: str | None = CAPTION, media: int = 1, snapshot: bool = True
) -> ValidationSubject:
    return ValidationSubject(
        tenant_id=uuid4(),
        creative_id=uuid4(),
        version=1,
        content_sha256="0" * 64,
        actor="creator-a",
        language=Language.EN,
        channel=Channel.FACEBOOK,
        post_format=PostFormat.FEED_IMAGE,
        caption=caption,
        media=tuple(
            MediaInput(position, uuid4(), MediaKind.IMAGE, "image/png", "1" * 64, "v-1")
            for position in range(media)
        ),
        study_id=uuid4(),
        study_snapshot_id=uuid4() if snapshot else None,
        study_snapshot_version=1 if snapshot else None,
        study_facts=StudyFacts.model_validate(SYNTHETIC_FACTS) if snapshot else None,
        policy=POLICY,
    )


def _stored_run(
    text: str | None, *, low_confidence_words: int = 0, is_simulated: bool = False
) -> ValidationRun:
    ocr = (
        None
        if text is None
        else StoredOcr(
            text=text, low_confidence_words=low_confidence_words, is_simulated=is_simulated
        )
    )
    stored = StoredResult(gates=[], rule_results=[], findings=[], coverage_gaps=[], ocr=ocr)
    return ValidationRun(id=uuid4(), result=stored.model_dump(mode="json"))


def _read_image(
    text: str | None = IMAGE_TEXT, **trust: Any
) -> tuple[dict[ComponentKind, ComponentResult], AsyncSession]:
    # One image whose NRC-8 run finished and kept its text (or none).
    run = _stored_run(text, **trust)
    check = MediaCheck(
        position=0,
        asset_id=uuid4(),
        storage_version_id="v-1",
        checksum_sha256="1" * 64,
        status=ComponentStatus.COMPLETED,
        outcome=Outcome.PASS,
        validation_run_id=run.id,
    )
    image = ComponentResult(
        component=ComponentKind.IMAGE,
        status=ComponentStatus.COMPLETED,
        outcome=Outcome.PASS,
        media_checks=(check,),
    )
    return {ComponentKind.IMAGE: image}, cast(AsyncSession, StoredRuns((run,)))


def _unread_image(
    status: ComponentStatus,
) -> tuple[dict[ComponentKind, ComponentResult], AsyncSession]:
    check = MediaCheck(
        position=0,
        asset_id=uuid4(),
        storage_version_id="v-1",
        checksum_sha256="1" * 64,
        status=status,
        outcome=None,
        detail="Waiting for the image check to run.",
    )
    image = ComponentResult(component=ComponentKind.IMAGE, status=status, media_checks=(check,))
    return {ComponentKind.IMAGE: image}, cast(AsyncSession, StoredRuns())


def _validator() -> CrossMediaValidator:
    # The provider is never asked: the code checks are replaced below.
    return CrossMediaValidator(cast(PolicyContextProvider, object()), 1.0, get_settings())


def _evaluation(outcome: Outcome) -> rules.Evaluation:
    return rules.Evaluation(
        outcome=outcome, gates=[], rule_results=[], findings=[], coverage_gaps=[]
    )


@pytest.fixture
def code_checks(monkeypatch: pytest.MonkeyPatch) -> Callable[[Outcome], None]:
    # What the request's code checks (no model) would find: a fixed outcome.
    def set_outcome(outcome: Outcome) -> None:
        async def evaluate(
            self: CrossMediaValidator, *args: object
        ) -> tuple[rules.Evaluation, list[Any], str]:
            return _evaluation(outcome), [], "Checked in the request."

        monkeypatch.setattr(CrossMediaValidator, "_evaluate", evaluate)

    set_outcome(Outcome.PASS)
    return set_outcome


@dataclass
class Admission:
    # SIMULATED job_admission: records each admission and answers as scripted.
    answer: Admitted = field(default_factory=lambda: Admitted(job_id=JOB_ID))
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def admit(self, db: object, subject: ValidationSubject, **kwargs: Any) -> Admitted:
        self.calls.append(kwargs)
        return self.answer


@pytest.fixture
def admission(monkeypatch: pytest.MonkeyPatch) -> Admission:
    fake = Admission()
    monkeypatch.setattr(job_admission, "admit", fake.admit)
    return fake


# ---- Queued as a job, never judged in the request.


async def test_two_texts_that_are_read_queue_a_cross_media_job(
    admission: Admission, code_checks: Callable[[Outcome], None]
) -> None:
    subject = _subject()
    earlier, db = _read_image()

    result = await _validator().check(db, subject, earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.PENDING, None)
    assert (result.job_id, result.waits_on) == (JOB_ID, CROSS_MEDIA_WAITS_ON)
    assert result.validation_run_id is None
    [call] = admission.calls
    assert call["job_kind"] == CROSS_MEDIA_JOB_KIND
    assert call["target"] == cross_media_target(subject)
    parts = [rules.TextPart("the caption", CAPTION), rules.TextPart("the image", IMAGE_TEXT)]
    assert call["key"] == cross_media_reuse_key(
        parts, call["target"], POLICY, call["settings"], call["now"].date()
    )
    # No text of the media comes back in the component.
    assert result.extracted_text is None
    assert IMAGE_TEXT not in repr(result)


async def test_the_pending_component_has_the_captions_pending_shape(
    admission: Admission,
) -> None:
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, None)

    assert result.detail == components.WAITING_DETAIL
    assert (len(result.rule_results), len(result.findings), len(result.coverage_gaps)) == (0, 0, 0)
    # Nothing was checked in this request, so no usage row.
    assert result.provider is None


async def test_at_the_limit_or_budget_it_stays_pending_with_no_job(admission: Admission) -> None:
    admission.answer = Admitted()
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.job_id, result.waits_on) == (
        ComponentStatus.PENDING,
        None,
        CROSS_MEDIA_WAITS_ON,
    )
    assert result.detail == components.WAITING_FOR_SLOT_DETAIL
    assert len(admission.calls) == 1


@pytest.mark.parametrize("outcome", [Outcome.PASS, Outcome.FAIL, Outcome.NEEDS_REVIEW])
async def test_a_finished_equal_run_is_the_result_without_a_job(
    admission: Admission, outcome: Outcome
) -> None:
    result_rule = RuleResult(
        rule_id="FED-02", rule_version=1, mandatory=True, result=RuleResultValue.PASS
    )
    stored = StoredResult(
        gates=[], rule_results=[result_rule], findings=[], coverage_gaps=[]
    ).model_dump(mode="json")
    run = ValidationRun(id=uuid4(), outcome=outcome, result=stored)
    admission.answer = Admitted(run=run)
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, outcome)
    assert (result.job_id, result.validation_run_id) == (None, run.id)
    assert [item.rule_id for item in result.rule_results] == ["FED-02"]
    assert result.provider == components.CROSS_MEDIA_JOB_PROVIDER


# ---- What stays in the request: nothing for a model to judge, or text that is not final.


@pytest.fixture
def no_job(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*args: object, **kwargs: object) -> Admitted:
        raise AssertionError("a job was queued")

    monkeypatch.setattr(job_admission, "admit", refused)


async def test_fewer_than_two_texts_pass_without_a_job(no_job: None) -> None:
    earlier, db = _read_image("")

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, Outcome.PASS)
    assert result.detail == CROSS_MEDIA_NO_TEXT_DETAIL


async def test_a_post_with_one_text_passes_without_a_job(no_job: None) -> None:
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(caption=None), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, Outcome.PASS)


async def test_no_policy_is_rules_missing_without_a_job(no_job: None) -> None:
    earlier, db = _read_image()

    result = await _validator().check(db, replace(_subject(), policy=None), earlier, None)

    assert result.status is ComponentStatus.RULES_MISSING


async def test_no_study_snapshot_is_never_a_pass_and_queues_nothing(no_job: None) -> None:
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(snapshot=False), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.NOT_AVAILABLE, None)


async def test_an_image_still_being_checked_keeps_it_pending_without_a_job(no_job: None) -> None:
    earlier, db = _unread_image(ComponentStatus.PENDING)

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.waits_on) == (ComponentStatus.PENDING, IMAGE_WAITS_ON)
    assert result.job_id is None


async def test_an_image_whose_text_was_not_read_is_never_a_pass_and_queues_nothing(
    no_job: None,
) -> None:
    earlier, db = _unread_image(ComponentStatus.EXTRACTION_FAILED)

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.EXTRACTION_FAILED, None)


async def test_a_run_that_kept_no_text_is_never_a_pass_and_queues_nothing(no_job: None) -> None:
    earlier, db = _read_image(None)

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.EXTRACTION_FAILED, None)


@pytest.mark.parametrize("trust", [{"low_confidence_words": 2}, {"is_simulated": True}])
async def test_doubtful_image_text_never_passes_and_queues_nothing(
    no_job: None, code_checks: Callable[[Outcome], None], trust: dict[str, Any]
) -> None:
    earlier, db = _read_image(**trust)

    result = await _validator().check(db, _subject(), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, Outcome.NEEDS_REVIEW)
    assert any("may be wrong" in gap.reason for gap in result.coverage_gaps)
    assert result.job_id is None


async def test_a_failure_found_in_the_request_stays_a_failure(
    no_job: None, code_checks: Callable[[Outcome], None]
) -> None:
    code_checks(Outcome.FAIL)
    earlier, db = _read_image(low_confidence_words=2)

    result = await _validator().check(db, _subject(), earlier, None)

    assert result.outcome is Outcome.FAIL


# ---- A refresh reads the job and its stored run.


def _previous(job_id: UUID = JOB_ID) -> ComponentResult:
    return ComponentResult(
        component=ComponentKind.CROSS_MEDIA,
        status=ComponentStatus.PENDING,
        waits_on=CROSS_MEDIA_WAITS_ON,
        job_id=job_id,
    )


def _statement_hash() -> str:
    parts = [rules.TextPart("the caption", CAPTION), rules.TextPart("the image", IMAGE_TEXT)]
    return validations.input_hash(TEXT, cross_media_statement(parts))


def _finished(
    outcome: Outcome | None = Outcome.PASS, *, input_hash: str | None = None, version: int = 1
) -> ValidationRun:
    stored = StoredResult(gates=[], rule_results=[], findings=[], coverage_gaps=[])
    return ValidationRun(
        id=JOB_ID,
        outcome=outcome,
        input_hash=input_hash or _statement_hash(),
        client_creative_version=version,
        result=stored.model_dump(mode="json"),
    )


@pytest.fixture
def job_lookup(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # SIMULATED job_admission.job_and_run: answers with whatever the test puts in "answer".
    box: dict[str, Any] = {"answer": (None, None), "copied": []}

    async def job_and_run(*args: object) -> tuple[Job | None, ValidationRun | None]:
        answer: tuple[Job | None, ValidationRun | None] = box["answer"]
        return answer

    async def copied(db: object, subject: object, source: ValidationRun) -> ValidationRun:
        box["copied"].append(source)
        return replace_run(source)

    monkeypatch.setattr(job_admission, "job_and_run", job_and_run)
    monkeypatch.setattr(job_admission, "copied", copied)
    return box


def replace_run(source: ValidationRun) -> ValidationRun:
    return ValidationRun(
        id=uuid4(),
        outcome=source.outcome,
        input_hash=source.input_hash,
        client_creative_version=1,
        result=source.result,
    )


@pytest.mark.parametrize("state", [ExecutionState.QUEUED, ExecutionState.RUNNING])
async def test_a_job_still_running_keeps_it_pending(
    job_lookup: dict[str, Any], code_checks: Callable[[Outcome], None], state: ExecutionState
) -> None:
    job_lookup["answer"] = (Job(id=JOB_ID, state=state), None)
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, _previous())

    assert (result.status, result.job_id) == (ComponentStatus.PENDING, JOB_ID)
    assert result.waits_on == CROSS_MEDIA_WAITS_ON


@pytest.mark.parametrize("outcome", [Outcome.PASS, Outcome.FAIL, Outcome.NEEDS_REVIEW])
async def test_a_finished_jobs_run_becomes_the_result(
    job_lookup: dict[str, Any], code_checks: Callable[[Outcome], None], outcome: Outcome
) -> None:
    run = _finished(outcome)
    job_lookup["answer"] = (Job(id=JOB_ID, state=ExecutionState.SUCCEEDED), run)
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, _previous())

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, outcome)
    assert (result.job_id, result.validation_run_id) == (JOB_ID, run.id)
    assert job_lookup["copied"] == []


async def test_a_run_stored_for_another_version_is_copied_to_this_one(
    job_lookup: dict[str, Any], code_checks: Callable[[Outcome], None]
) -> None:
    run = _finished(version=2)
    job_lookup["answer"] = (Job(id=JOB_ID, state=ExecutionState.SUCCEEDED), run)
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, _previous())

    assert job_lookup["copied"] == [run]
    assert result.validation_run_id != run.id
    assert result.outcome is Outcome.PASS


def _stopped_cases() -> list[tuple[Job | None, ValidationRun | None]]:
    def job(state: ExecutionState) -> Job:
        return Job(id=JOB_ID, state=state, failure_message="the model was unreachable")

    return [
        (job(ExecutionState.FAILED), None),
        (job(ExecutionState.CANCELLED), None),
        (None, None),
        (job(ExecutionState.SUCCEEDED), None),
        (job(ExecutionState.SUCCEEDED), _finished(None)),
        (job(ExecutionState.SUCCEEDED), _finished(input_hash="f" * 64)),
    ]


@pytest.mark.parametrize(
    "answer",
    _stopped_cases(),
    ids=["failed", "cancelled", "gone", "no-run", "run-without-outcome", "hash-mismatch"],
)
async def test_a_job_that_stops_without_a_matching_run_never_passes(
    job_lookup: dict[str, Any],
    code_checks: Callable[[Outcome], None],
    answer: tuple[Job | None, ValidationRun | None],
) -> None:
    job_lookup["answer"] = answer
    # Even when the code checks in the request find nothing wrong.
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, _previous())

    assert (result.status, result.outcome) == (ComponentStatus.COMPLETED, Outcome.NEEDS_REVIEW)
    assert result.job_id == JOB_ID
    assert result.validation_run_id is None
    assert any("did not finish" in gap.reason for gap in result.coverage_gaps)


async def test_a_job_that_stops_keeps_a_failure_the_code_checks_found(
    job_lookup: dict[str, Any], code_checks: Callable[[Outcome], None]
) -> None:
    code_checks(Outcome.FAIL)
    job_lookup["answer"] = (Job(id=JOB_ID, state=ExecutionState.FAILED), None)
    earlier, db = _read_image()

    result = await _validator().check(db, _subject(), earlier, _previous())

    assert result.outcome is Outcome.FAIL


# ---- The job's target and reuse key.

LIVE = {"validation_model_mode": "live", "bedrock_validation_model_id": NOVA_LITE_MODEL_ID}
DAY = date(2026, 12, 17)
PARTS = [rules.TextPart("the caption", CAPTION), rules.TextPart("the image", IMAGE_TEXT)]


POST = _subject()


def _key(
    parts: list[rules.TextPart] = PARTS,
    policy: PolicyBundleRead = POLICY,
    settings: dict[str, Any] = LIVE,
    day: date = DAY,
    snapshot_version: int = 1,
) -> str:
    target = cross_media_target(POST)
    assert target is not None
    return cross_media_reuse_key(
        parts,
        replace(target, snapshot_version=snapshot_version),
        policy,
        get_settings().model_copy(update=settings),
        day,
    )


def test_the_statement_is_the_texts_in_order_under_their_labels() -> None:
    statement = cross_media_statement(PARTS)

    assert (
        statement
        == f"{STATEMENT_PREAMBLE}\n\n[the caption]\n{CAPTION}\n\n[the image]\n{IMAGE_TEXT}"
    )


def test_the_target_is_the_posts_snapshot_and_none_without_one() -> None:
    subject = _subject()
    target = cross_media_target(subject)

    assert target is not None
    assert (target.snapshot_id, target.snapshot_version) == (subject.study_snapshot_id, 1)
    assert target.caption == CAPTION
    assert cross_media_target(_subject(snapshot=False)) is None


def test_an_equal_post_has_an_equal_key() -> None:
    assert _key() == _key(parts=list(PARTS))


@pytest.mark.parametrize(
    "change",
    [
        {"parts": [PARTS[0], rules.TextPart("the image", "Another line.")]},
        # The same words under other sources are another key.
        {"parts": [PARTS[0], rules.TextPart("the video", IMAGE_TEXT)]},
        {"parts": [*PARTS, rules.TextPart("image 2", "More words.")]},
        {"policy": POLICY.model_copy(update={"version": 2})},
        {"policy": POLICY.model_copy(update={"policy_bundle_id": uuid4()})},
        {"snapshot_version": 2},
        {"day": date(2026, 12, 18)},
        {"settings": {**LIVE, "bedrock_validation_model_id": "other-model"}},
        {"settings": {**LIVE, "validation_model_mode": "simulator"}},
    ],
    ids=[
        "text",
        "source",
        "more-sources",
        "policy-version",
        "policy-bundle",
        "snapshot",
        "day",
        "judge-model",
        "judge-mode",
    ],
)
def test_everything_the_result_depends_on_changes_the_key(change: dict[str, Any]) -> None:
    assert _key(**change) != _key()


def test_the_evaluation_version_changes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _key()

    monkeypatch.setattr(rules, "EVALUATION_VERSION", "checks-next")

    assert _key() != before


def test_the_key_is_never_a_caption_jobs_key() -> None:
    target = cross_media_target(POST)
    assert target is not None
    statement = cross_media_statement(PARTS)

    settings = get_settings().model_copy(update=LIVE)
    caption_key = validations.reuse_key(TEXT, statement, target, POLICY, settings, DAY)

    assert _key() != caption_key


# ---- The admission both text jobs share (reuse, join, limit, budget, queue).


@dataclass
class Calls:
    # SIMULATED validations functions: what each answers, and what was called in order.
    reused: ValidationRun | None = None
    joined: Job | None = None
    refused: Exception | None = None
    refused_by: str = "check_active_limit"
    live: list[bool] = field(default_factory=list)
    queued: list[dict[str, Any]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    seen = Calls()

    async def reusable(*args: object) -> ValidationRun | None:
        seen.order.append("reusable")
        return seen.reused

    async def admission_lock(*args: object) -> None:
        seen.order.append("admission_lock")

    async def joinable(*args: object, **kwargs: object) -> Job | None:
        seen.order.append("joinable")
        return seen.joined

    async def check_active_limit(*args: object) -> None:
        seen.order.append("check_active_limit")
        if seen.refused is not None and seen.refused_by == "check_active_limit":
            raise seen.refused

    async def check_daily_budget(*args: object, live: bool) -> None:
        seen.order.append("check_daily_budget")
        seen.live.append(live)
        if seen.refused is not None and seen.refused_by == "check_daily_budget":
            raise seen.refused

    async def queue_job(*args: object, **kwargs: Any) -> UUID:
        seen.order.append("queue_job")
        seen.queued.append(kwargs)
        return JOB_ID

    for function in (
        reusable,
        admission_lock,
        joinable,
        check_active_limit,
        check_daily_budget,
        queue_job,
    ):
        monkeypatch.setattr(validations, function.__name__, function)
    return seen


async def _admit(settings: Any = None) -> Admitted:
    texts = [rules.TextPart("the caption", CAPTION), rules.TextPart("the image", IMAGE_TEXT)]
    target = cross_media_target(_subject())
    assert target is not None
    settings = settings or get_settings()
    return await job_admission.admit(
        cast(AsyncSession, object()),
        _subject(),
        job_kind=CROSS_MEDIA_JOB_KIND,
        key=cross_media_reuse_key(texts, target, POLICY, settings, date(2026, 12, 17)),
        target=target,
        policy=POLICY,
        settings=settings,
        now=datetime(2026, 12, 17, tzinfo=UTC),
    )


async def test_admission_queues_a_cross_media_job_within_the_limit_and_budget(
    calls: Calls,
) -> None:
    admitted = await _admit()

    assert admitted == Admitted(job_id=JOB_ID)
    # The caption job's order: reuse, lock, join, the two early checks, then queue.
    assert calls.order == [
        "reusable",
        "admission_lock",
        "joinable",
        "check_active_limit",
        "check_daily_budget",
        "queue_job",
    ]
    [queued] = calls.queued
    assert queued["job_kind"] == CROSS_MEDIA_JOB_KIND
    assert queued["client"] is True


async def test_admission_checks_the_daily_budget_as_live_only_in_live_mode(
    calls: Calls,
) -> None:
    await _admit(get_settings().model_copy(update={"validation_model_mode": "live"}))
    await _admit(get_settings().model_copy(update={"validation_model_mode": "simulator"}))

    assert calls.live == [True, False]


async def test_admission_joins_a_running_job_without_the_limit_checks(calls: Calls) -> None:
    calls.joined = Job(id=JOB_ID)

    assert await _admit() == Admitted(job_id=JOB_ID)
    assert calls.queued == []
    assert "check_active_limit" not in calls.order


@pytest.mark.parametrize(
    ("refused_by", "error"),
    [
        ("check_active_limit", ValidationLimitError()),
        ("check_daily_budget", ValidationBudgetError()),
    ],
)
async def test_admission_at_the_limit_or_budget_queues_nothing(
    calls: Calls, refused_by: str, error: Exception
) -> None:
    calls.refused, calls.refused_by = error, refused_by

    assert await _admit() == Admitted()
    assert calls.queued == []
