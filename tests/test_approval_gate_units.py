# Pure parts of the approval gate (NRC-12) that the API can't reach yet: media authorizations.
# In main an uploaded image can't be attached to a creative version, so these rules are checked
# here directly until that link exists.

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.models.enums import (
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
            channel_account=None,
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
