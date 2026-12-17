# Pure parts of the approval gate (NRC-12) that the API can't reach yet: media authorizations,
# placements an approval can't hold through the API, and text-only clearances. In main an uploaded
# image can't be attached to a creative version and every format is an image, so these rules are
# checked here directly until those exist.

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.core.errors import AppError
from app.models import Approval
from app.models.enums import (
    ApprovalDecision,
    Channel,
    ExecutionState,
    IdentifiablePerson,
    Language,
    Outcome,
    PostFormat,
    RecruitmentStatus,
    StaleReason,
    ValidationInputKind,
)
from app.schemas.approvals import (
    CLIENT_MANIFEST_SCHEMA,
    ApprovalManifest,
    BlockerCode,
    ManifestAsset,
    ManifestContent,
    ManifestCreative,
    ManifestMediaAuthorization,
    ManifestPlacement,
    ManifestPolicy,
    ManifestStudy,
    ManifestValidationReport,
    ManifestValidationRun,
)
from app.schemas.validations import CoverageGap, CoverageGapCode, RuleResult, RuleResultValue
from app.services.approval_gate import (
    LatestSnapshot,
    StoredRun,
    VersionState,
    _content_hash,
    evaluate,
    manifest_sha256,
    media_blockers,
    required_kinds,
    stale_findings,
)
from app.services.approval_placement import (
    DispatchPlacement,
    MissingFrom,
    PlacementField,
    PlacementRefusal,
    placement_refusal,
)
from app.services.approvals import DispatchClearance
from app.services.image_validation_jobs import low_confidence_reason
from app.services.validations import input_hash

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _media(
    person: IdentifiablePerson = IdentifiablePerson.YES,
    ref: str | None = "consent-form-2026-114",
    channels: tuple[str, ...] = ("facebook",),
    expires_at: datetime | None = NOW + timedelta(days=90),
) -> ManifestMediaAuthorization:
    return ManifestMediaAuthorization(
        upload_id=uuid4(),
        identifiable_person=person,
        usage_authorization_ref=ref,
        permitted_channels=list(channels),
        authorization_expires_at=expires_at,
    )


@pytest.mark.parametrize(
    ("entry", "codes"),
    [
        pytest.param(_media(), [], id="authorized"),
        pytest.param(_media(IdentifiablePerson.NO, ref=None, channels=()), [], id="no-person"),
        pytest.param(_media(ref=None), ["MEDIA_AUTHORIZATION_MISSING"], id="no-reference"),
        pytest.param(
            _media(IdentifiablePerson.UNKNOWN, ref=None),
            ["MEDIA_AUTHORIZATION_MISSING"],
            id="unknown-person",
        ),
        pytest.param(
            _media(channels=("instagram",)), ["MEDIA_CHANNEL_NOT_PERMITTED"], id="other-channel"
        ),
        pytest.param(
            _media(expires_at=NOW), ["MEDIA_AUTHORIZATION_EXPIRED"], id="expires-exactly-now"
        ),
    ],
)
def test_media_needs_a_current_authorization_for_the_channel(
    entry: ManifestMediaAuthorization, codes: list[str]
) -> None:
    blockers = media_blockers([entry], Channel.FACEBOOK, NOW)

    assert [blocker.code.value for blocker in blockers] == codes


_ASSET = ManifestAsset(
    asset_id=UUID(int=7),
    checksum_sha256="a" * 64,
    s3_version_id=None,
    mime_type="image/jpeg",
    size_bytes=1000,
    width_px=1080,
    height_px=1350,
)


def _image_run() -> ManifestValidationRun:
    return ManifestValidationRun(
        input_kind=ValidationInputKind.IMAGE,
        validation_run_id=uuid4(),
        outcome=Outcome.PASS,
        input_hash=_ASSET.checksum_sha256,
        policy_bundle_version=1,
    )


def _state(media: list[ManifestMediaAuthorization]) -> VersionState:
    snapshot_id = uuid4()
    manifest = ApprovalManifest(
        creative=ManifestCreative(creative_id=uuid4(), version=1, authors=["creator-a"]),
        content=ManifestContent(
            prompt="Invite adults to learn about the study.",
            caption=None,
            language=Language.EN,
            script=None,
        ),
        placement=ManifestPlacement(
            channel=Channel.FACEBOOK,
            post_format=PostFormat.FEED_IMAGE,
            channel_account_id=None,
            audience=None,
            site=None,
            destination_url=None,
        ),
        asset=_ASSET,
        study=ManifestStudy(study_id=uuid4(), snapshot_id=snapshot_id, snapshot_version=1),
        policy=None,
        validation_runs=[_image_run()],
        media_authorizations=media,
    )
    return VersionState(
        current_version=1,
        manifest=manifest,
        runs={},
        latest_snapshot=LatestSnapshot(snapshot_id, 1, RecruitmentStatus.RECRUITING, None, None),
    )


def _in_window(
    starts_at: datetime | None,
    ends_at: datetime | None,
    status: RecruitmentStatus = RecruitmentStatus.RECRUITING,
) -> VersionState:
    state = _state([])
    snapshot_id = state.manifest.study.snapshot_id
    assert snapshot_id is not None
    return replace(
        state, latest_snapshot=LatestSnapshot(snapshot_id, 1, status, starts_at, ends_at)
    )


DAY = timedelta(days=1)


@pytest.mark.parametrize(
    ("starts_at", "ends_at", "status", "recruitment"),
    [
        pytest.param(None, None, RecruitmentStatus.RECRUITING, None, id="no-dates"),
        pytest.param(NOW - 30 * DAY, None, RecruitmentStatus.RECRUITING, None, id="open-ended"),
        pytest.param(NOW, NOW + DAY, RecruitmentStatus.RECRUITING, None, id="starts-exactly-now"),
        pytest.param(NOW - DAY, NOW + DAY, RecruitmentStatus.RECRUITING, None, id="inside"),
        pytest.param(NOW - 30 * DAY, NOW, RecruitmentStatus.RECRUITING, "past", id="ends-now"),
        pytest.param(NOW - 30 * DAY, NOW - DAY, RecruitmentStatus.RECRUITING, "past", id="ended"),
        pytest.param(None, NOW - DAY, RecruitmentStatus.RECRUITING, "past", id="ended-no-start"),
        pytest.param(NOW + DAY, None, RecruitmentStatus.RECRUITING, "future", id="not-started"),
        pytest.param(None, None, RecruitmentStatus.CLOSED, "closed", id="closed-by-source"),
    ],
)
def test_the_gate_reads_the_recruitment_window_at_the_time_of_the_check(
    starts_at: datetime | None,
    ends_at: datetime | None,
    status: RecruitmentStatus,
    recruitment: str | None,
) -> None:
    # The stored status says recruiting in every case but the last: the dates decide (NRC-2).
    state = _in_window(starts_at, ends_at, status)

    blockers = [b for b in evaluate(state, NOW).blockers if b.code is BlockerCode.STUDY_CLOSED]
    findings = stale_findings(state.manifest, NOW + 30 * DAY, state, NOW)

    assert len(blockers) == (0 if recruitment is None else 1)
    assert [(f.reason, f.details.get("recruitment")) for f in findings] == (
        [] if recruitment is None else [(StaleReason.STUDY_CLOSED, recruitment)]
    )


def test_an_ended_window_says_recruitment_ended_rather_than_closed() -> None:
    [blocker] = [
        b
        for b in evaluate(_in_window(None, NOW - DAY), NOW).blockers
        if b.code is BlockerCode.STUDY_CLOSED
    ]

    assert "has ended" in blocker.message


def test_an_approval_goes_stale_when_its_media_authorization_expires() -> None:
    state = _state([_media(expires_at=NOW + timedelta(hours=1))])

    before = stale_findings(state.manifest, NOW + timedelta(days=30), state, NOW)
    after = stale_findings(
        state.manifest, NOW + timedelta(days=30), state, NOW + timedelta(hours=1)
    )

    assert before == []
    assert [finding.reason for finding in after] == [StaleReason.MEDIA_AUTHORIZATION_EXPIRED]


def test_the_manifest_hash_changes_with_any_field() -> None:
    state = _state([])
    changed = state.manifest.model_copy(
        update={"content": state.manifest.content.model_copy(update={"caption": "New caption."})}
    )

    assert manifest_sha256(state.manifest) == manifest_sha256(state.manifest.model_copy())
    assert manifest_sha256(changed) != manifest_sha256(state.manifest)


ACCOUNT = UUID("6f1d2c3b-4a5e-4f60-8b71-92a3b4c5d6e7")
APPROVED = DispatchPlacement(
    Channel.FACEBOOK, ACCOUNT, destination_url="https://example.org/bp-study"
)


@pytest.mark.parametrize(
    ("approved", "target", "refusal"),
    [
        pytest.param(APPROVED, APPROVED, None, id="same-placement"),
        pytest.param(
            DispatchPlacement(Channel.FACEBOOK, None),
            DispatchPlacement(Channel.FACEBOOK, ACCOUNT),
            PlacementRefusal(MissingFrom.APPROVAL, [PlacementField.CHANNEL_ACCOUNT_ID]),
            id="approval-names-no-account",
        ),
        pytest.param(
            APPROVED,
            DispatchPlacement(Channel.FACEBOOK, None, destination_url=APPROVED.destination_url),
            PlacementRefusal(MissingFrom.DISPATCH, [PlacementField.CHANNEL_ACCOUNT_ID]),
            id="dispatch-names-no-account",
        ),
        pytest.param(
            APPROVED,
            DispatchPlacement(Channel.FACEBOOK, ACCOUNT),
            PlacementRefusal(None, [PlacementField.DESTINATION_URL]),
            id="link-dropped",
        ),
        pytest.param(
            APPROVED,
            DispatchPlacement(Channel.FACEBOOK, uuid4(), audience="Adults over 65"),
            PlacementRefusal(
                None,
                [
                    PlacementField.CHANNEL_ACCOUNT_ID,
                    PlacementField.AUDIENCE,
                    PlacementField.DESTINATION_URL,
                ],
            ),
            id="everything-else",
        ),
    ],
)
def test_a_dispatch_must_go_exactly_where_the_approval_allows(
    approved: DispatchPlacement, target: DispatchPlacement, refusal: PlacementRefusal | None
) -> None:
    assert placement_refusal(approved, target) == refusal


def test_a_text_clearance_carries_no_media() -> None:
    manifest = _state([]).manifest.model_copy(
        update={
            "placement": _state([]).manifest.placement.model_copy(
                update={"channel_account_id": ACCOUNT}
            ),
            "asset": None,
        }
    )
    approval = Approval(
        id=uuid4(),
        creative_id=manifest.creative.creative_id,
        creative_version=1,
        decision=ApprovalDecision.APPROVE,
        manifest_sha256=manifest_sha256(manifest),
    )

    clearance = DispatchClearance.of(approval, manifest)

    assert (clearance.asset_id, clearance.asset_ids) == (None, ())
    assert clearance.placement == DispatchPlacement(Channel.FACEBOOK, ACCOUNT)


# ---- How the gate reads a stored brief or caption run (NRC-7 stores them from the worker).

POLICY = ManifestPolicy(policy_bundle_id=uuid4(), version=3)
GAP_NO_CONTEXT = CoverageGap(
    reason="Policy evidence was not gathered for this run (GRAPH_MISSING), so its mandatory "
    "rules can't be assessed."
)
GAP_SIMULATED = CoverageGap(
    reason="Semantic rules were judged by the SIMULATED model check; this is not evidence."
)


def _result(
    rule_id: str, value: RuleResultValue, *, mandatory: bool = True, reason: str | None = None
) -> RuleResult:
    return RuleResult(
        rule_id=rule_id, rule_version=1, mandatory=mandatory, result=value, reason=reason
    )


def _brief_state(
    outcome: Outcome | None,
    results: list[RuleResult],
    gaps: list[CoverageGap] | None = None,
) -> VersionState:
    state = _state([])
    manifest = state.manifest.model_copy(update={"policy": POLICY})
    run = StoredRun(
        id=uuid4(),
        input_kind=ValidationInputKind.BRIEF,
        outcome=outcome,
        input_hash=input_hash(ValidationInputKind.BRIEF, manifest.content.prompt or ""),
        policy_bundle_id=POLICY.policy_bundle_id,
        policy_bundle_version=POLICY.version,
        rule_results=tuple(results),
        coverage_gaps=tuple(gaps or ()),
    )
    return replace(state, manifest=manifest, runs={ValidationInputKind.BRIEF: run})


def _brief_codes(state: VersionState) -> list[str]:
    evaluation = evaluate(state, NOW)
    return [
        blocker.code.value
        for blocker in evaluation.blockers
        if blocker.input_kind is ValidationInputKind.BRIEF
    ]


@pytest.mark.parametrize(
    ("outcome", "results", "gaps", "codes"),
    [
        pytest.param(
            Outcome.PASS, [_result("REC-02", RuleResultValue.PASS)], [], [], id="clean-pass"
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [_result("REC-02", RuleResultValue.UNABLE_TO_ASSESS)],
            [GAP_NO_CONTEXT],
            ["RULE_UNABLE_TO_ASSESS", "VALIDATION_INCOMPLETE"],
            id="no-policy-context",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [],
            [CoverageGap(reason="The policy context selected no rules for this text.")],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            id="no-rules-selected",
        ),
        pytest.param(
            Outcome.PASS,
            [_result("REC-02", RuleResultValue.PASS)],
            [GAP_SIMULATED],
            ["VALIDATION_INCOMPLETE"],
            id="simulated-model-check",
        ),
        pytest.param(
            Outcome.PASS,
            [_result("REC-02", RuleResultValue.PASS)],
            [
                CoverageGap(
                    rule_id="REC-05", reason="The policy context for this rule is incomplete."
                )
            ],
            ["VALIDATION_INCOMPLETE"],
            id="gap-on-a-rule-without-a-result",
        ),
        pytest.param(
            Outcome.PASS,
            [
                _result("REC-02", RuleResultValue.PASS),
                _result("REC-06", RuleResultValue.UNABLE_TO_ASSESS, mandatory=False),
            ],
            [CoverageGap(rule_id="REC-06", reason="No automated check exists for this rule yet.")],
            [],
            id="optional-rule-gap-is-a-warning",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [
                _result("REC-02", RuleResultValue.PASS),
                _result("REC-06", RuleResultValue.FAIL, mandatory=False),
            ],
            [],
            [],
            id="optional-fail-is-adjudicated",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [_result("REC-02", RuleResultValue.PASS)],
            [],
            ["VALIDATION_UNRESOLVED"],
            id="needs-review-the-rules-do-not-explain",
        ),
        pytest.param(None, [], [], ["VALIDATION_UNRESOLVED"], id="no-outcome"),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [_result("REC-02", RuleResultValue.FAIL)],
            [GAP_SIMULATED],
            ["VALIDATION_FAILED"],
            id="a-failed-mandatory-rule-fails-whatever-the-outcome",
        ),
    ],
)
def test_a_brief_run_counts_only_when_its_rule_results_explain_it(
    outcome: Outcome | None,
    results: list[RuleResult],
    gaps: list[CoverageGap],
    codes: list[str],
) -> None:
    assert _brief_codes(_brief_state(outcome, results, gaps)) == codes


def test_an_optional_failure_needs_an_adjudication_and_nothing_else() -> None:
    state = _brief_state(
        Outcome.NEEDS_REVIEW,
        [
            _result("REC-02", RuleResultValue.PASS),
            _result("REC-06", RuleResultValue.FAIL, mandatory=False),
        ],
    )

    evaluation = evaluate(state, NOW)

    assert [(item.rule_id, item.result) for item in evaluation.adjudications_required] == [
        ("REC-06", RuleResultValue.FAIL)
    ]


def test_a_run_of_another_text_or_policy_is_stale() -> None:
    state = _brief_state(Outcome.PASS, [_result("REC-02", RuleResultValue.PASS)])
    run = state.runs[ValidationInputKind.BRIEF]
    other_text = replace(state, runs={ValidationInputKind.BRIEF: replace(run, input_hash="0" * 64)})
    other_policy = replace(
        state,
        runs={ValidationInputKind.BRIEF: replace(run, policy_bundle_version=POLICY.version - 1)},
    )

    assert _brief_codes(other_text) == ["VALIDATION_STALE"]
    assert _brief_codes(other_policy) == ["VALIDATION_STALE"]


def test_the_content_hash_refuses_a_kind_the_gate_does_not_check() -> None:
    # Image text is advice, not an approval input: it must not quietly hash the brief (api#56).
    with pytest.raises(AppError, match="image_text"):
        _content_hash(ValidationInputKind.IMAGE_TEXT, prompt="p", caption="c", checksum=None)


def _listed(asset_id: UUID) -> ManifestAsset:
    return ManifestAsset(
        asset_id=asset_id,
        checksum_sha256="c" * 64,
        s3_version_id="v1",
        mime_type="image/png",
        size_bytes=2048,
        width_px=1080,
        height_px=1080,
    )


def test_a_list_is_never_judged_without_its_archive_state() -> None:
    # NRC-32: a loader built with read_archive=False (dispatch, reconciliation) gives no archive
    # state; evaluate() must refuse it rather than pass an archived image.
    state = _state([])
    items = [_listed(uuid4()), _listed(uuid4())]
    manifest = state.manifest.model_copy(update={"asset": items[0], "assets": items})
    unread = replace(state, manifest=manifest, archived_items=None)

    with pytest.raises(AppError, match="archive state of the listed images"):
        evaluate(unread, NOW)
    # The same state with the archive read is judged normally.
    assert evaluate(replace(unread, archived_items=frozenset()), NOW).blockers


# ---- Coverage gaps a reviewer may acknowledge (low OCR confidence) and those they may not.

GAP_LOW_CONFIDENCE = CoverageGap(
    reason=low_confidence_reason(2),
    code=CoverageGapCode.LOW_OCR_CONFIDENCE,
)
GAP_SIMULATED_OCR = CoverageGap(
    reason="The text was read by the SIMULATED OCR engine; this is not evidence.",
    code=CoverageGapCode.SIMULATED_OCR,
)
GAP_MEDIA_HOLD = CoverageGap(
    reason="The image's usage authorization is EXPIRED, so the media gate needs a person's "
    "review before this image can be used.",
    code=CoverageGapCode.MEDIA_AUTHORIZATION,
)
PASSED = [_result("REC-02", RuleResultValue.PASS)]


@pytest.mark.parametrize(
    ("outcome", "results", "gaps", "codes", "gap_ids"),
    [
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_LOW_CONFIDENCE],
            [],
            ["LOW_OCR_CONFIDENCE:0"],
            id="low-confidence-alone-is-acknowledged",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_LOW_CONFIDENCE.model_copy(update={"code": None})],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            [],
            id="a-gap-stored-before-codes-stays-blocked",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_SIMULATED_OCR],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            [],
            id="simulated-ocr-is-never-acknowledged",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_LOW_CONFIDENCE, GAP_SIMULATED_OCR],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            ["LOW_OCR_CONFIDENCE:0"],
            id="all-or-nothing-with-a-simulated-read",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_LOW_CONFIDENCE, GAP_MEDIA_HOLD],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            ["LOW_OCR_CONFIDENCE:0"],
            id="all-or-nothing-with-a-media-hold",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            PASSED,
            [GAP_LOW_CONFIDENCE, GAP_SIMULATED],
            ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"],
            ["LOW_OCR_CONFIDENCE:0"],
            id="all-or-nothing-with-a-simulated-model-check",
        ),
        pytest.param(
            None,
            PASSED,
            [GAP_LOW_CONFIDENCE],
            ["VALIDATION_UNRESOLVED"],
            ["LOW_OCR_CONFIDENCE:0"],
            id="no-outcome-stays-unresolved",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [_result("REC-02", RuleResultValue.FAIL)],
            [GAP_LOW_CONFIDENCE],
            ["VALIDATION_FAILED"],
            [],
            id="a-failed-mandatory-rule-still-fails",
        ),
        pytest.param(
            Outcome.NEEDS_REVIEW,
            [*PASSED, _result("REC-06", RuleResultValue.UNABLE_TO_ASSESS, mandatory=False)],
            [
                CoverageGap(rule_id="REC-06", reason="No automated check exists for this rule."),
                GAP_LOW_CONFIDENCE,
            ],
            [],
            ["LOW_OCR_CONFIDENCE:1"],
            id="the-id-is-the-gaps-place-in-the-run",
        ),
    ],
)
def test_only_a_low_confidence_gap_can_be_acknowledged_and_only_when_it_is_all_that_is_left(
    outcome: Outcome | None,
    results: list[RuleResult],
    gaps: list[CoverageGap],
    codes: list[str],
    gap_ids: list[str],
) -> None:
    state = _brief_state(outcome, results, gaps)

    evaluation = evaluate(state, NOW)

    assert _brief_codes(state) == codes
    assert [item.gap_id for item in evaluation.gap_acknowledgements_required] == gap_ids


def test_a_required_gap_names_its_run_code_and_text() -> None:
    state = _brief_state(Outcome.NEEDS_REVIEW, PASSED, [GAP_LOW_CONFIDENCE])
    run = state.runs[ValidationInputKind.BRIEF]

    [item] = evaluate(state, NOW).gap_acknowledgements_required

    assert item.model_dump() == {
        "validation_run_id": run.id,
        "input_kind": ValidationInputKind.BRIEF,
        "gap_id": "LOW_OCR_CONFIDENCE:0",
        "code": CoverageGapCode.LOW_OCR_CONFIDENCE,
        "reason": GAP_LOW_CONFIDENCE.reason,
    }


def test_a_needs_review_rule_and_a_low_confidence_gap_are_both_required() -> None:
    state = _brief_state(
        Outcome.NEEDS_REVIEW,
        [*PASSED, _result("REC-04", RuleResultValue.NEEDS_REVIEW)],
        [GAP_LOW_CONFIDENCE],
    )

    evaluation = evaluate(state, NOW)

    assert _brief_codes(state) == []
    assert [item.rule_id for item in evaluation.adjudications_required] == ["REC-04"]
    assert [item.gap_id for item in evaluation.gap_acknowledgements_required] == [
        "LOW_OCR_CONFIDENCE:0"
    ]


@pytest.mark.parametrize(
    ("code", "advice"),
    [
        (CoverageGapCode.OCR_FAILED, "Validate the image again."),
        (CoverageGapCode.IMAGE_READ_FAILED, "Validate the image again."),
        (CoverageGapCode.DEADLINE_PASSED, "Validate the image again."),
        (CoverageGapCode.OCR_TOO_LARGE, "Use a smaller image and validate it."),
    ],
)
def test_an_image_whose_text_was_not_read_stays_blocked_and_says_what_to_do(
    code: CoverageGapCode, advice: str
) -> None:
    # No text was read, so no rule was checked: nothing here is for a reviewer to acknowledge.
    reason = "The text in the image could not be read; a person must review it."
    state = _brief_state(
        Outcome.NEEDS_REVIEW,
        [_result("REC-02", RuleResultValue.UNABLE_TO_ASSESS, reason=reason)],
        [CoverageGap(rule_id="REC-02", reason=reason, code=code)],
    )

    evaluation = evaluate(state, NOW)

    [blocker] = [b for b in evaluation.blockers if b.input_kind is ValidationInputKind.BRIEF]
    assert (blocker.code, blocker.rule_id) == (BlockerCode.RULE_UNABLE_TO_ASSESS, "REC-02")
    assert blocker.message.endswith(advice)
    assert evaluation.gap_acknowledgements_required == []


@pytest.mark.parametrize("post_format", [PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE])
def test_every_image_format_needs_a_validated_image(post_format: PostFormat) -> None:
    # A Story image skipped the image check before NRC-32.
    kinds = required_kinds(caption="c", post_format=post_format)

    assert ValidationInputKind.IMAGE in kinds


@pytest.mark.parametrize(
    ("post_format", "asset", "runs", "stale"),
    [
        pytest.param(PostFormat.STORY_IMAGE, _ASSET, [], True, id="story-approved-before-nrc-32"),
        pytest.param(PostFormat.STORY_IMAGE, None, [], True, id="story-without-image"),
        pytest.param(PostFormat.FEED_IMAGE, _ASSET, [], True, id="feed-without-image-run"),
        pytest.param(PostFormat.STORY_IMAGE, _ASSET, [_image_run()], False, id="story-checked"),
    ],
)
def test_an_approval_without_an_image_check_is_stale_for_an_image_format(
    post_format: PostFormat,
    asset: ManifestAsset | None,
    runs: list[ManifestValidationRun],
    stale: bool,
) -> None:
    # An approval given before Story images were checked (NRC-32) holds no image run: dispatch,
    # reconcile and the history read must all see it as stale.
    state = _state([])
    placement = state.manifest.placement.model_copy(update={"post_format": post_format})
    manifest = state.manifest.model_copy(
        update={"placement": placement, "asset": asset, "validation_runs": runs}
    )
    state = replace(state, manifest=manifest)

    findings = stale_findings(manifest, NOW + DAY, state, NOW)

    assert [finding.reason for finding in findings] == (
        [StaleReason.IMAGE_NOT_VALIDATED] if stale else []
    )
    if stale:
        assert findings[0].details == {"post_format": post_format.value}


_POLICY = ManifestPolicy(policy_bundle_id=UUID(int=3), version=2)


def _client_report(**changes: object) -> ManifestValidationReport:
    report = ManifestValidationReport(
        report_id=uuid4(),
        content_sha256="c" * 64,
        state=ExecutionState.SUCCEEDED,
        outcome=Outcome.PASS,
        ready_for_approval=True,
        policy_bundle_id=_POLICY.policy_bundle_id,
        policy_bundle_version=_POLICY.version,
        study_snapshot_version=1,
        validation_run_ids=[uuid4(), uuid4()],
    )
    return report.model_copy(update=changes)


@pytest.mark.parametrize("post_format", [PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE])
@pytest.mark.parametrize(
    ("asset", "report", "stale"),
    [
        pytest.param(_ASSET, _client_report(), False, id="image-checked-in-report"),
        pytest.param(_ASSET, None, True, id="no-report"),
        pytest.param(
            _ASSET,
            _client_report(state=ExecutionState.RUNNING, outcome=None, ready_for_approval=False),
            True,
            id="image-check-still-running",
        ),
        pytest.param(
            _ASSET,
            _client_report(outcome=Outcome.NEEDS_REVIEW, ready_for_approval=False),
            True,
            id="report-not-cleared",
        ),
        pytest.param(_ASSET, _client_report(policy_bundle_version=1), True, id="older-policy"),
        pytest.param(None, _client_report(), True, id="no-image"),
    ],
)
def test_a_client_post_counts_its_image_checked_only_through_a_clearing_report(
    post_format: PostFormat,
    asset: ManifestAsset | None,
    report: ManifestValidationReport | None,
    stale: bool,
) -> None:
    # A client post (NRC-40) has no stored image run of its own: its image is checked in the
    # validation report the approval names, so only a report that clears the gate counts.
    state = _state([])
    placement = state.manifest.placement.model_copy(update={"post_format": post_format})
    manifest = state.manifest.model_copy(
        update={
            "manifest_schema": CLIENT_MANIFEST_SCHEMA,
            "placement": placement,
            "asset": asset,
            "policy": _POLICY,
            "validation_runs": [],
            "validation_report": report,
        }
    )
    state = replace(state, manifest=manifest)

    findings = stale_findings(manifest, NOW + DAY, state, NOW)

    assert [finding.reason for finding in findings] == (
        [StaleReason.IMAGE_NOT_VALIDATED] if stale else []
    )


def _client_manifest_state(post_format: PostFormat, asset: ManifestAsset | None) -> VersionState:
    state = _state([])
    placement = state.manifest.placement.model_copy(update={"post_format": post_format})
    manifest = state.manifest.model_copy(
        update={
            "manifest_schema": CLIENT_MANIFEST_SCHEMA,
            "placement": placement,
            "asset": asset,
            "policy": _POLICY,
            "validation_runs": [],
            "validation_report": _client_report(),
        }
    )
    return replace(state, manifest=manifest)


@pytest.mark.parametrize(
    ("post_format", "asset", "codes"),
    [
        (PostFormat.SHORT_VIDEO, _ASSET, []),
        (PostFormat.SHORT_VIDEO, None, [BlockerCode.VIDEO_MISSING]),
        (PostFormat.FEED_IMAGE, None, [BlockerCode.IMAGE_MISSING]),
    ],
    ids=["reel-with-video", "reel-without-video", "feed-image-without-image"],
)
def test_a_client_reel_is_approvable_with_its_video_and_blocked_without_it(
    post_format: PostFormat, asset: ManifestAsset | None, codes: list[BlockerCode]
) -> None:
    state = _client_manifest_state(post_format, asset)

    blockers = [
        blocker.code
        for blocker in evaluate(state, NOW).blockers
        if blocker.code in {BlockerCode.VIDEO_MISSING, BlockerCode.IMAGE_MISSING}
    ]

    assert blockers == codes
    assert evaluate(state, NOW).adjudications_required == []


def test_a_generated_post_is_not_cleared_by_a_report() -> None:
    # Only a client manifest reads the report; a generated image still needs its own image run.
    state = _state([])
    manifest = state.manifest.model_copy(
        update={"policy": _POLICY, "validation_runs": [], "validation_report": _client_report()}
    )
    state = replace(state, manifest=manifest)

    findings = stale_findings(manifest, NOW + DAY, state, NOW)

    assert [finding.reason for finding in findings] == [StaleReason.IMAGE_NOT_VALIDATED]


# ---- The gap text a creator reads when words could not be read clearly (NRC-12).


def test_one_word_is_singular() -> None:
    reason = low_confidence_reason(1)

    assert reason.startswith("1 word could not be read clearly.")
    assert "for that word." in reason
    assert "1 words" not in reason
    assert "those words" not in reason


@pytest.mark.parametrize("count", [2, 7, 120])
def test_more_words_are_plural(count: int) -> None:
    reason = low_confidence_reason(count)

    assert reason.startswith(f"{count} words could not be read clearly.")
    assert "for those words." in reason
    assert "that word" not in reason


@pytest.mark.parametrize("count", [1, 3])
def test_the_text_says_what_it_is_and_what_to_do(count: int) -> None:
    reason = low_confidence_reason(count)

    assert "small, blurred or background text" in reason
    assert "clothing, screens or signs" in reason
    assert "the checks could not be completed" in reason
    assert (
        "says nothing about the study, who can join, results or payment, send it for review"
        in reason
    )
    assert "If it could say something that matters, regenerate the image." in reason


@pytest.mark.parametrize("count", [1, 3])
def test_the_text_is_not_developer_wording(count: int) -> None:
    reason = low_confidence_reason(count).lower()

    assert "ocr" not in reason
    assert "confidence" not in reason
    assert "word(s)" not in reason
