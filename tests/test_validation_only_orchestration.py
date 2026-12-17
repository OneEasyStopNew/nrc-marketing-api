"""The combining rules of the validation-only report, without a database.

The validators here are SIMULATED stand-ins; the disclosure validator is the real one.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ValidationRun
from app.models.enums import Channel, ExecutionState, Language, Outcome, PostFormat
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import MediaCheck, ReportBlockerCode
from app.schemas.validations import RuleResult, RuleResultValue
from app.services.validation_only import orchestration
from app.services.validation_only.components import (
    NO_DISCLOSURE_RULE_DETAIL,
    DisclosureCoverageValidator,
)
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    MediaInput,
    MediaPin,
    NotAvailableValidator,
    ValidationSubject,
)
from app.services.validation_only.versions import VersionContent, content_sha256
from app.services.validations import StoredOcr, StoredResult
from scripts.seed_demo import SYNTHETIC_FACTS, demo_policy_rules

# None of the validators below touch the session.
NO_DB = cast(AsyncSession, object())
POLICY = PolicyBundleRead(
    policy_bundle_id=uuid4(),
    version=1,
    name="[SYNTHETIC] rules",
    source_ref="synthetic:test",
    is_synthetic=True,
    approved_by="synthetic-fixture",
    approved_at=datetime(2026, 11, 1, tzinfo=UTC),
    rules=[PolicyRule.model_validate(rule) for rule in demo_policy_rules()],
)
# The bundle's disclosure rule in place of its legacy id (REC-07 in the demo seed).
FACT_POLICY = POLICY.model_copy(
    update={
        "rules": [
            rule.model_copy(update={"rule_id": "FACT-02"}) if rule.rule_id == "REC-07" else rule
            for rule in POLICY.rules
        ]
    }
)
# The synthetic study's required wording (SYNTHETIC_FACTS).
DISCLOSED = "This is a research study. Taking part is voluntary."


def _subject(
    *,
    caption: str | None = "Hello",
    media: int = 0,
    snapshot: bool = True,
    storage_version: str | None = "v-1",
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
            MediaInput(position, uuid4(), MediaKind.IMAGE, "image/png", "1" * 64, storage_version)
            for position in range(media)
        ),
        study_id=uuid4(),
        study_snapshot_id=uuid4() if snapshot else None,
        study_snapshot_version=1 if snapshot else None,
        study_facts=StudyFacts.model_validate(SYNTHETIC_FACTS) if snapshot else None,
        policy=POLICY,
    )


@dataclass(frozen=True, slots=True)
class Fixed:
    """SIMULATED validator that always answers the same result."""

    result: ComponentResult

    @property
    def component(self) -> ComponentKind:
        return self.result.component

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        return self.result


def _done(
    kind: ComponentKind, outcome: Outcome = Outcome.PASS, text: str | None = None
) -> ComponentResult:
    return ComponentResult(
        component=kind, status=ComponentStatus.COMPLETED, outcome=outcome, extracted_text=text
    )


def _status(kind: ComponentKind, status: ComponentStatus) -> ComponentResult:
    return ComponentResult(component=kind, status=status)


def _all_pass(subject: ValidationSubject) -> list[ComponentResult]:
    required = orchestration.mandatory(subject)
    return [
        _done(kind) if required[kind] else _status(kind, ComponentStatus.NOT_APPLICABLE)
        for kind in orchestration.ORDER
    ]


def _caption(
    value: RuleResultValue, rule_id: str = "REC-07", text: str = "Join us"
) -> ComponentResult:
    # The caption check's result with its judgement of the disclosure rule.
    outcome = Outcome.PASS if value is RuleResultValue.PASS else Outcome.FAIL
    judged = RuleResult(rule_id=rule_id, rule_version=1, mandatory=True, result=value)
    return replace(_done(ComponentKind.CAPTION, outcome, text), rule_results=(judged,))


def _with(results: list[ComponentResult], result: ComponentResult) -> list[ComponentResult]:
    return [result if item.component is result.component else item for item in results]


@pytest.mark.parametrize(
    ("caption", "media", "expected"),
    [
        ("Hi", 0, {ComponentKind.CAPTION, ComponentKind.DISCLOSURES}),
        (None, 1, {ComponentKind.IMAGE, ComponentKind.DISCLOSURES}),
        (
            "Hi",
            1,
            {
                ComponentKind.CAPTION,
                ComponentKind.IMAGE,
                ComponentKind.DISCLOSURES,
                ComponentKind.CROSS_MEDIA,
            },
        ),
        (None, 2, {ComponentKind.IMAGE, ComponentKind.DISCLOSURES, ComponentKind.CROSS_MEDIA}),
    ],
)
def test_mandatory_components_follow_the_content(
    caption: str | None, media: int, expected: set[ComponentKind]
) -> None:
    required = orchestration.mandatory(_subject(caption=caption, media=media))

    assert {kind for kind, needed in required.items() if needed} == expected


def test_all_mandatory_components_passing_is_ready_but_not_approved() -> None:
    subject = _subject(media=1)

    combined = orchestration.combine(subject, _all_pass(subject))

    assert (combined.state, combined.outcome, combined.ready_for_approval) == (
        ExecutionState.SUCCEEDED,
        Outcome.PASS,
        True,
    )
    assert combined.blockers == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (ComponentStatus.NOT_AVAILABLE, ReportBlockerCode.COMPONENT_NOT_AVAILABLE),
        (ComponentStatus.EXTRACTION_FAILED, ReportBlockerCode.EXTRACTION_FAILED),
        (ComponentStatus.RULES_MISSING, ReportBlockerCode.RULES_MISSING),
    ],
)
def test_an_unsettled_mandatory_component_can_never_pass(
    status: ComponentStatus, code: ReportBlockerCode
) -> None:
    subject = _subject(media=1)
    results = _with(_all_pass(subject), _status(ComponentKind.IMAGE, status))

    combined = orchestration.combine(subject, results)

    assert combined.outcome is Outcome.NEEDS_REVIEW
    assert combined.ready_for_approval is False
    assert (code, ComponentKind.IMAGE) in {(b.code, b.component) for b in combined.blockers}


def test_a_pending_mandatory_component_leaves_the_report_running_without_outcome() -> None:
    subject = _subject(media=1)
    results = _with(_all_pass(subject), _status(ComponentKind.IMAGE, ComponentStatus.PENDING))
    results = _with(results, _done(ComponentKind.CAPTION, Outcome.FAIL))

    combined = orchestration.combine(subject, results)

    # Even a failure elsewhere is not reported until every mandatory component has settled.
    assert (combined.state, combined.outcome) == (ExecutionState.RUNNING, None)


def test_a_failure_wins_over_a_missing_component() -> None:
    subject = _subject(media=1)
    results = _with(_all_pass(subject), _status(ComponentKind.IMAGE, ComponentStatus.NOT_AVAILABLE))
    results = _with(results, _done(ComponentKind.CAPTION, Outcome.FAIL))

    combined = orchestration.combine(subject, results)

    assert combined.outcome is Outcome.FAIL
    assert ReportBlockerCode.OUTCOME_FAIL in {blocker.code for blocker in combined.blockers}


def test_missing_study_context_needs_review_even_when_components_pass() -> None:
    subject = _subject(snapshot=False)

    combined = orchestration.combine(subject, _all_pass(subject))

    assert combined.outcome is Outcome.NEEDS_REVIEW
    codes = {blocker.code for blocker in combined.blockers}
    assert ReportBlockerCode.STUDY_CONTEXT_MISSING in codes


def test_media_without_a_storage_version_is_never_ready() -> None:
    subject = _subject(media=1, storage_version=None)

    combined = orchestration.combine(subject, _all_pass(subject))

    assert combined.outcome is Outcome.NEEDS_REVIEW
    assert combined.ready_for_approval is False
    assert (ReportBlockerCode.STORAGE_VERSION_MISSING, ComponentKind.IMAGE) in {
        (blocker.code, blocker.component) for blocker in combined.blockers
    }


def _one_image(asset_id: UUID, storage_version: str | None) -> VersionContent:
    return VersionContent(
        caption=DISCLOSED,
        media=(MediaInput(0, asset_id, MediaKind.IMAGE, "image/png", "1" * 64, storage_version),),
        language=Language.EN,
        channel=Channel.FACEBOOK,
        post_format=PostFormat.FEED_IMAGE,
        study_snapshot_id=None,
    )


def test_the_content_hash_pins_the_upload_and_storage_version_not_only_the_bytes() -> None:
    asset = uuid4()
    same_bytes = [
        _one_image(asset, "v-1"),
        _one_image(asset, "v-2"),
        _one_image(asset, None),
        _one_image(uuid4(), "v-1"),
    ]

    hashes = {content_sha256(content) for content in same_bytes}

    assert len(hashes) == len(same_bytes)
    assert content_sha256(_one_image(asset, "v-1")) == content_sha256(_one_image(asset, "v-1"))


def test_a_missing_storage_version_never_matches_a_present_one() -> None:
    asset = uuid4()
    checked = MediaPin(asset, "v-1", "1" * 64)

    assert MediaPin(asset, None, "1" * 64) != checked
    assert MediaPin(asset, "v-2", "1" * 64) != checked
    assert MediaPin(uuid4(), "v-1", "1" * 64) != checked
    assert MediaPin(asset, "v-1", "1" * 64) == checked


def test_a_component_reports_an_outcome_exactly_when_completed() -> None:
    with pytest.raises(ValueError, match="exactly when it completed"):
        ComponentResult(
            component=ComponentKind.IMAGE, status=ComponentStatus.PENDING, outcome=Outcome.PASS
        )


async def test_a_missing_validator_is_not_available_never_skipped() -> None:
    subject = _subject(caption=DISCLOSED, media=1)
    validators: dict[ComponentKind, ComponentValidator] = {
        ComponentKind.CAPTION: Fixed(_caption(RuleResultValue.PASS, text=DISCLOSED)),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
    }

    results = await orchestration.run_components(NO_DB, subject, validators)

    by_kind = {result.component: result for result in results}
    assert by_kind[ComponentKind.IMAGE].status is ComponentStatus.NOT_AVAILABLE
    assert by_kind[ComponentKind.CROSS_MEDIA].status is ComponentStatus.NOT_AVAILABLE
    assert by_kind[ComponentKind.DISCLOSURES].outcome is Outcome.PASS


async def test_disclosure_found_only_in_the_media_text_passes() -> None:
    subject = _subject(caption="Join us", media=1)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL),
        ComponentKind.IMAGE: _done(ComponentKind.IMAGE, text=DISCLOSED),
    }

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert result.outcome is Outcome.PASS


@pytest.mark.parametrize(
    ("image", "status"),
    [
        (
            _status(ComponentKind.IMAGE, ComponentStatus.PENDING),
            ComponentStatus.PENDING,
        ),
        (
            _status(ComponentKind.IMAGE, ComponentStatus.EXTRACTION_FAILED),
            ComponentStatus.EXTRACTION_FAILED,
        ),
        # Completed but reported no text: treated as unreadable, never as clean.
        (_done(ComponentKind.IMAGE), ComponentStatus.EXTRACTION_FAILED),
    ],
)
async def test_disclosure_missing_from_the_caption_waits_for_unread_media(
    image: ComponentResult, status: ComponentStatus
) -> None:
    subject = _subject(caption="Join us", media=1)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert result.status is status
    assert result.outcome is None


async def test_disclosure_missing_everywhere_fails() -> None:
    subject = _subject(caption="Join us")
    earlier = {ComponentKind.CAPTION: _caption(RuleResultValue.FAIL)}

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert result.outcome is Outcome.FAIL
    assert {rule.result for rule in result.rule_results} == {"FAIL"}


async def test_disclosure_without_policy_reports_missing_rules() -> None:
    subject = replace(_subject(), policy=None)

    result = await DisclosureCoverageValidator().check(NO_DB, subject, {}, None)

    assert result.status is ComponentStatus.RULES_MISSING


# ---- FACT-02 (the study's required wording) from the caption check's result.


@dataclass(frozen=True, slots=True)
class StoredRuns:
    # SIMULATED session: answers the image runs' query with the given runs.
    runs: tuple[ValidationRun, ...]

    async def scalars(self, statement: object) -> tuple[ValidationRun, ...]:
        return self.runs


def _fact_subject(*, media: int = 0) -> ValidationSubject:
    return replace(_subject(caption="Join us", media=media), policy=FACT_POLICY)


def _image_read(
    ocr_text: str, *, low_confidence_words: int = 0, is_simulated: bool = False
) -> tuple[ComponentResult, AsyncSession]:
    # An image whose NRC-8 run kept its text and, like every such run, left FACT-02 unjudged.
    run_id = uuid4()
    check = MediaCheck(
        position=0,
        asset_id=uuid4(),
        storage_version_id="v-1",
        checksum_sha256="1" * 64,
        status=ComponentStatus.COMPLETED,
        outcome=Outcome.PASS,
        validation_run_id=run_id,
    )
    stored = StoredResult(
        gates=[],
        rule_results=[],
        findings=[],
        coverage_gaps=[],
        ocr=StoredOcr(
            text=ocr_text, low_confidence_words=low_confidence_words, is_simulated=is_simulated
        ),
    )
    run = ValidationRun(id=run_id, result=stored.model_dump(mode="json"))
    image = replace(_done(ComponentKind.IMAGE), media_checks=(check,))
    return image, cast(AsyncSession, StoredRuns((run,)))


def _image_judged(value: RuleResultValue) -> ComponentResult:
    # An image whose NRC-8 run judged FACT-02 itself.
    check = MediaCheck(
        position=0,
        asset_id=uuid4(),
        storage_version_id="v-1",
        checksum_sha256="1" * 64,
        status=ComponentStatus.COMPLETED,
        outcome=Outcome.PASS,
        validation_run_id=uuid4(),
        rule_results=[RuleResult(rule_id="FACT-02", rule_version=1, mandatory=True, result=value)],
    )
    return replace(_done(ComponentKind.IMAGE), media_checks=(check,))


async def test_fact02_wording_missing_from_the_caption_fails() -> None:
    earlier = {ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02")}

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert [(item.rule_id, item.result) for item in result.rule_results] == [
        ("FACT-02", RuleResultValue.FAIL)
    ]


async def test_fact02_wording_in_the_caption_passes() -> None:
    earlier = {ComponentKind.CAPTION: _caption(RuleResultValue.PASS, "FACT-02", DISCLOSED)}

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(), earlier, None)

    assert result.outcome is Outcome.PASS
    assert [(item.rule_id, item.result) for item in result.rule_results] == [
        ("FACT-02", RuleResultValue.PASS)
    ]


def _note(result: ComponentResult) -> str:
    return result.detail or ""


async def test_fact02_wording_only_in_the_image_text_stays_fail_with_an_information_line() -> None:
    image, db = _image_read(f"Join now. {DISCLOSED}")
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert [item.result for item in result.rule_results] == [RuleResultValue.FAIL]
    assert "The wording is in the image, but the rule checks captions only." in _note(result)


@pytest.mark.parametrize(
    ("ocr_text", "trust"),
    [
        (f"Join now. {DISCLOSED}", {"low_confidence_words": 2}),
        (f"Join now. {DISCLOSED}", {"is_simulated": True}),
    ],
    ids=["low-confidence-match", "simulated-match"],
)
async def test_fact02_doubtful_image_text_keeps_the_caption_fail_and_says_so(
    ocr_text: str, trust: dict[str, Any]
) -> None:
    image, db = _image_read(ocr_text, **trust)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert [item.result for item in result.rule_results] == [RuleResultValue.FAIL]
    assert "read with low confidence" in _note(result)
    assert "The wording is in" not in _note(result)


@pytest.mark.parametrize("trust", [{"low_confidence_words": 2}, {"is_simulated": True}])
async def test_fact02_doubtful_image_text_without_the_wording_stays_fail_with_no_note(
    trust: dict[str, Any],
) -> None:
    image, db = _image_read("Join now.", **trust)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert "wording" not in _note(result)


async def test_fact02_doubtful_image_text_does_not_hide_a_caption_that_passed() -> None:
    image, db = _image_read("Join now.", is_simulated=True)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.PASS, "FACT-02", DISCLOSED),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.PASS


async def test_fact02_caption_pass_with_no_media_text_stays_pass() -> None:
    image, db = _image_read("Join now.")
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.PASS, "FACT-02", DISCLOSED),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert (result.outcome, result.detail) == (Outcome.PASS, "Required disclosure found.")


async def test_fact02_image_text_without_the_wording_still_fails() -> None:
    image, db = _image_read("Join now.")
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert "wording" not in _note(result)


@pytest.mark.parametrize(
    ("media", "named"),
    [
        (_done(ComponentKind.IMAGE, text=DISCLOSED), "the image"),
        (_image_judged(RuleResultValue.PASS), "the image"),
        (_done(ComponentKind.VIDEO, text=DISCLOSED), "the video"),
    ],
    ids=["image-text", "nrc8-judgement", "video-text"],
)
async def test_fact02_wording_only_in_the_media_stays_fail_with_an_information_line(
    media: ComponentResult, named: str
) -> None:
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        media.component: media,
    }

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert f"The wording is in {named}, but the rule checks captions only." in _note(result)


@pytest.mark.parametrize(
    "media",
    [
        _status(ComponentKind.IMAGE, ComponentStatus.PENDING),
        _status(ComponentKind.IMAGE, ComponentStatus.EXTRACTION_FAILED),
        _status(ComponentKind.VIDEO, ComponentStatus.NOT_AVAILABLE),
        _done(ComponentKind.IMAGE),
    ],
    ids=["pending", "unread", "video-not-available", "no-text-kept"],
)
async def test_fact02_unread_or_pending_media_does_not_change_the_caption_result(
    media: ComponentResult,
) -> None:
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        media.component: media,
    }

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(media=1), earlier, None)

    assert result.status is ComponentStatus.COMPLETED
    assert result.outcome is Outcome.FAIL


async def test_fact02_a_video_run_failing_the_rule_does_not_fail_a_passing_caption() -> None:
    video = replace(
        _done(ComponentKind.VIDEO, Outcome.FAIL),
        rule_results=(
            RuleResult(
                rule_id="FACT-02", rule_version=1, mandatory=True, result=RuleResultValue.FAIL
            ),
        ),
    )
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.PASS, "FACT-02", DISCLOSED),
        ComponentKind.VIDEO: video,
    }

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(media=1), earlier, None)

    assert result.outcome is Outcome.PASS


async def test_fact02_failed_caption_with_doubtful_image_text_and_a_clean_video_stays_fail() -> (
    None
):
    image, db = _image_read(f"Join now. {DISCLOSED}", is_simulated=True)
    # A clean video: it passed and, like every video run, left FACT-02 unjudged.
    video = _done(ComponentKind.VIDEO, Outcome.PASS)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL, "FACT-02"),
        image.component: image,
        ComponentKind.VIDEO: video,
    }

    result = await DisclosureCoverageValidator().check(db, _fact_subject(media=2), earlier, None)

    assert result.outcome is Outcome.FAIL
    assert [item.result for item in result.rule_results] == [RuleResultValue.FAIL]
    assert "read with low confidence" in _note(result)


async def test_fact02_with_a_caption_that_could_not_be_checked_takes_its_status() -> None:
    earlier = {
        ComponentKind.CAPTION: _status(ComponentKind.CAPTION, ComponentStatus.EXTRACTION_FAILED),
        ComponentKind.IMAGE: _done(ComponentKind.IMAGE, text=DISCLOSED),
    }

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(media=1), earlier, None)

    assert (result.status, result.outcome) == (ComponentStatus.EXTRACTION_FAILED, None)


async def test_rec07_doubtful_image_text_still_needs_review() -> None:
    # The legacy rule keeps the NRC-40 decision: media can pass it, so doubtful text can't.
    image, db = _image_read("Join now.", is_simulated=True)
    subject = _subject(media=1)
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.FAIL),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(db, subject, earlier, None)

    assert result.outcome is Outcome.NEEDS_REVIEW


async def test_fact02_without_required_wording_never_passes_on_media_text() -> None:
    # Nothing to look for is not finding it: the caption check's UNABLE_TO_ASSESS stands.
    subject = _fact_subject(media=1)
    facts = cast(StudyFacts, subject.study_facts).model_copy(update={"required_disclosures": []})
    image, db = _image_read("Join now.")
    earlier = {
        ComponentKind.CAPTION: _caption(RuleResultValue.UNABLE_TO_ASSESS, "FACT-02"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(
        db, replace(subject, study_facts=facts), earlier, None
    )

    assert result.outcome is Outcome.NEEDS_REVIEW
    assert [item.result for item in result.rule_results] == [RuleResultValue.UNABLE_TO_ASSESS]


async def test_fact02_waits_for_the_caption_check_even_with_the_wording_in_the_image() -> None:
    caption = ComponentResult(
        component=ComponentKind.CAPTION, status=ComponentStatus.PENDING, waits_on="caption job"
    )
    earlier = {
        ComponentKind.CAPTION: caption,
        ComponentKind.IMAGE: _done(ComponentKind.IMAGE, text=DISCLOSED),
    }

    result = await DisclosureCoverageValidator().check(NO_DB, _fact_subject(media=1), earlier, None)

    assert (result.status, result.outcome, result.waits_on) == (
        ComponentStatus.PENDING,
        None,
        "caption job",
    )


async def test_fact02_missing_from_the_policy_reports_missing_rules() -> None:
    policy = POLICY.model_copy(
        update={"rules": [rule for rule in POLICY.rules if rule.rule_id != "REC-07"]}
    )
    subject = replace(_subject(), policy=policy)
    earlier = {ComponentKind.CAPTION: _caption(RuleResultValue.PASS, "FACT-02", DISCLOSED)}

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert (result.status, result.detail) == (
        ComponentStatus.RULES_MISSING,
        NO_DISCLOSURE_RULE_DETAIL,
    )


async def test_refresh_keeps_settled_results_and_reruns_pending_ones() -> None:
    subject = _subject(media=1)
    stale_caption = _done(ComponentKind.CAPTION, Outcome.NEEDS_REVIEW, text=DISCLOSED)
    previous = {
        ComponentKind.CAPTION: stale_caption,
        ComponentKind.IMAGE: _status(ComponentKind.IMAGE, ComponentStatus.PENDING),
    }
    validators: dict[ComponentKind, ComponentValidator] = {
        ComponentKind.CAPTION: Fixed(_done(ComponentKind.CAPTION, text=DISCLOSED)),
        ComponentKind.IMAGE: Fixed(_done(ComponentKind.IMAGE, text="")),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
        ComponentKind.CROSS_MEDIA: NotAvailableValidator(ComponentKind.CROSS_MEDIA, "X", "x"),
    }

    results = await orchestration.run_components(NO_DB, subject, validators, previous)

    by_kind = {result.component: result for result in results}
    assert by_kind[ComponentKind.CAPTION] is stale_caption
    assert by_kind[ComponentKind.IMAGE].status is ComponentStatus.COMPLETED
