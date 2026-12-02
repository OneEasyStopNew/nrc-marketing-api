# Pure parts of the approval gate (NRC-12) that the API can't reach yet: media authorizations,
# placements an approval can't hold through the API, and text-only clearances. In main an uploaded
# image can't be attached to a creative version and every format is an image, so these rules are
# checked here directly until those exist.

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.models import Approval
from app.models.enums import (
    ApprovalDecision,
    Channel,
    IdentifiablePerson,
    Language,
    PostFormat,
    RecruitmentStatus,
    StaleReason,
)
from app.schemas.approvals import (
    ApprovalManifest,
    ManifestContent,
    ManifestCreative,
    ManifestMediaAuthorization,
    ManifestPlacement,
    ManifestStudy,
)
from app.services.approval_gate import (
    LatestSnapshot,
    VersionState,
    manifest_sha256,
    media_blockers,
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
        asset=None,
        study=ManifestStudy(study_id=uuid4(), snapshot_id=snapshot_id, snapshot_version=1),
        policy=None,
        validation_runs=[],
        media_authorizations=media,
    )
    return VersionState(
        current_version=1,
        manifest=manifest,
        runs={},
        latest_snapshot=LatestSnapshot(snapshot_id, 1, RecruitmentStatus.RECRUITING),
    )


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
            )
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
