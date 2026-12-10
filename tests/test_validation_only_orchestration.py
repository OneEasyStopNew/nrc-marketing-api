"""The combining rules of the validation-only report, without a database.

The validators here are SIMULATED stand-ins; the disclosure validator is the real one.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, ExecutionState, Language, Outcome, PostFormat
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import ReportBlockerCode
from app.services.validation_only import orchestration
from app.services.validation_only.components import DisclosureCoverageValidator
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    MediaInput,
    MediaPin,
    NotAvailableValidator,
    ValidationSubject,
)
from app.services.validation_only.versions import VersionContent, content_sha256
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
        ComponentKind.CAPTION: Fixed(_done(ComponentKind.CAPTION, text=DISCLOSED)),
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
        ComponentKind.CAPTION: _done(ComponentKind.CAPTION, text="Join us"),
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
        ComponentKind.CAPTION: _done(ComponentKind.CAPTION, text="Join us"),
        image.component: image,
    }

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert result.status is status
    assert result.outcome is None


async def test_disclosure_missing_everywhere_fails() -> None:
    subject = _subject(caption="Join us")
    earlier = {ComponentKind.CAPTION: _done(ComponentKind.CAPTION, text="Join us")}

    result = await DisclosureCoverageValidator().check(NO_DB, subject, earlier, None)

    assert result.outcome is Outcome.FAIL
    assert {rule.result for rule in result.rule_results} == {"FAIL"}


async def test_disclosure_without_policy_reports_missing_rules() -> None:
    subject = replace(_subject(), policy=None)

    result = await DisclosureCoverageValidator().check(NO_DB, subject, {}, None)

    assert result.status is ComponentStatus.RULES_MISSING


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
