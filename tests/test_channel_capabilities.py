# The channel capability registry (NRC-31): one versioned record per network, with evidence.

import hashlib
import re
from pathlib import Path

import pytest

from app.models.channel_accounts import AccountChannel, AccountState
from app.models.enums import PostFormat
from app.schemas.channel_capabilities import (
    Availability,
    CapabilityRecord,
    ChannelStatus,
    ConnectionState,
    ContentType,
    Network,
    Support,
)
from app.services import channel_accounts
from app.services.channel_capabilities import (
    PUBLISH_FLOW_NETWORKS,
    RECORDS,
    WAITING_FOR_PLATFORM_APPROVAL,
    availability,
    capability_record,
    channel_read,
    channel_status,
    connection_state,
    format_rule,
    publishable_types,
    publishing_available,
    render_matrix,
)
from app.services.publications import PUBLISHING_CHANNELS

DOCS = Path(__file__).resolve().parents[1] / "docs" / "social-accounts.md"
# (version, fingerprint of the whole record). Changing a record without bumping its version
# fails here. After bumping, put the new pair here (print it with _fingerprint).
KNOWN = {
    # Bumped by NRC-14 (text, Page Reel), NRC-32 (multi-photo posts, Page Stories) and NRC-9
    # (feed video).
    Network.FACEBOOK: ("meta-v26.0-2026-12-17", "199e76aef1a1f462"),
    # Bumped by NRC-15 (image, Reel; its own version) and NRC-32 (carousels, Stories,
    # mixed framing refused) and NRC-9 (feed video).
    Network.INSTAGRAM: ("instagram-v26.0-2026-12-17", "d8da38fef1a07038"),
    Network.THREADS: ("threads-v1.0-2026-12-01-nrc34", "e36f57f2c4d2810f"),
    Network.TIKTOK: ("tiktok-v2-2026-12-01-nrc35", "f85b47ea029418cc"),
    Network.LINKEDIN: ("linkedin-202611-nrc36-2026-12-01", "b5ded92636b83254"),
    Network.YOUTUBE: ("youtube-v3-2026-12-01-nrc37", "ef22d4d6240f48a1"),
    Network.PINTEREST: ("pinterest-v5-2026-12-01", "a018fb72d3d9aa4d"),
    Network.SNAPCHAT: ("snapchat-ppapi-v1-2026-12-01", "055949ee15df808f"),
    # Bumped by NRC-71 (text and text with one image built; media.write; PKCE required).
    Network.X: ("x-api-v2-2026-12-10-nrc71", "300d0347f330f620"),
}


def _fingerprint(record: CapabilityRecord) -> str:
    return hashlib.sha256(record.model_dump_json().encode()).hexdigest()[:16]


def test_every_network_has_one_record_with_evidence_and_every_content_type() -> None:
    assert list(RECORDS) == list(Network)
    for network, record in RECORDS.items():
        assert record.network is network
        assert record.evidence
        assert all(url.startswith("https://") for url in record.evidence)
        assert record.api_version
        assert record.scopes
        assert [rule.content_type for rule in record.formats] == list(ContentType)


def test_each_record_marks_what_cannot_be_published() -> None:
    # Unsupported, restricted and not-built content types are listed, never left out, and none
    # of them can be published even from a connected account.
    for record in RECORDS.values():
        blocked = {
            rule.content_type
            for rule in record.formats
            if rule.support is not Support.SUPPORTED or not rule.enabled
        }
        assert blocked, record.network
        assert not blocked & set(publishable_types(AccountState.CONNECTED, record))
        assert not any(
            rule.enabled and rule.support is Support.UNSUPPORTED for rule in record.formats
        )


@pytest.mark.parametrize("network", list(Network))
def test_a_record_cannot_change_without_a_new_version(network: Network) -> None:
    record = RECORDS[network]

    assert (record.version, _fingerprint(record)) == KNOWN[network], (
        f"{network} changed: bump its version and update KNOWN in this test"
    )


def test_every_account_channel_is_a_registered_network() -> None:
    # Channel tickets add AccountChannel values; each needs a Network value and a record.
    for channel in AccountChannel:
        assert capability_record(channel.value) is not None, channel
    assert capability_record("myspace") is None


def test_meta_records_agree_with_what_nrc13_shows_on_accounts() -> None:
    for channel in (AccountChannel.FACEBOOK, AccountChannel.INSTAGRAM):
        record = capability_record(channel.value)
        shown = channel_accounts.CAPABILITIES[channel]
        assert record is not None
        image = format_rule(record, ContentType.IMAGE)
        assert image is not None
        assert record.version == channel_accounts.CAPABILITY_VERSIONS[channel] == shown.version
        assert image.enabled is (PostFormat.FEED_IMAGE in shown.formats)
        story = format_rule(record, ContentType.STORY)
        assert story is not None
        assert story.enabled is (PostFormat.STORY_IMAGE in shown.formats)
        short_video = format_rule(record, ContentType.SHORT_VIDEO)
        assert short_video is not None
        assert short_video.enabled is shown.video
        assert list(image.mime_types) == shown.image_mime_types
        assert record.text_max_chars == shown.caption_max_chars
        text = format_rule(record, ContentType.TEXT)
        assert text is not None
        assert (text.support is Support.SUPPORTED) is shown.text_only


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (AccountState.CONNECTED, Availability.AVAILABLE),
        (AccountState.TEST_ONLY, Availability.TEST_ONLY),
        (AccountState.PENDING_APP_REVIEW, Availability.APP_REVIEW_PENDING),
        (AccountState.PERMISSION_MISSING, Availability.SCOPE_MISSING),
        (AccountState.EXPIRED, Availability.EXPIRED),
        (AccountState.REVOKED, Availability.REVOKED),
        (AccountState.DISCONNECTED, Availability.DISCONNECTED),
    ],
)
def test_each_account_state_has_its_own_availability(
    state: AccountState, expected: Availability
) -> None:
    facebook = RECORDS[Network.FACEBOOK]

    assert availability(state, facebook) is expected
    publishable = expected in {Availability.AVAILABLE, Availability.TEST_ONLY}
    built = [
        ContentType.TEXT,
        ContentType.IMAGE,
        ContentType.MULTI_IMAGE,
        ContentType.VIDEO,
        ContentType.SHORT_VIDEO,
        ContentType.STORY,
    ]
    assert publishable_types(state, facebook) == (built if publishable else [])


def test_a_network_without_a_built_content_type_never_publishes() -> None:
    # A channel icon on screen does not make a connected account publishable. Built from a real
    # record with nothing enabled, so it holds whichever connectors have shipped.
    record = RECORDS[Network.THREADS]
    unbuilt = record.model_copy(
        update={
            "formats": tuple(rule.model_copy(update={"enabled": False}) for rule in record.formats)
        }
    )

    assert availability(AccountState.CONNECTED, unbuilt) is Availability.NOT_BUILT
    assert publishable_types(AccountState.CONNECTED, unbuilt) == []
    assert availability(AccountState.CONNECTED, None) is Availability.NOT_BUILT


def test_the_docs_matrix_is_the_registry() -> None:
    text = DOCS.read_text(encoding="utf-8")
    found = re.search(r"<!-- matrix:start -->\n(.*?)\n<!-- matrix:end -->", text, re.DOTALL)

    assert found is not None
    assert found.group(1) == render_matrix()


def test_registry_values_cannot_be_changed_at_runtime() -> None:
    record = RECORDS[Network.FACEBOOK]

    with pytest.raises(TypeError):
        RECORDS[Network.FACEBOOK] = record  # type: ignore[index]  # proving it is read-only
    with pytest.raises(ValueError, match="frozen"):
        record.version = "edited"  # type: ignore[misc]  # proving the model is frozen


@pytest.mark.parametrize(
    ("state", "facebook", "tiktok"),
    [
        (AccountState.CONNECTED, ConnectionState.READY, ConnectionState.CONNECTED),
        (AccountState.TEST_ONLY, ConnectionState.TEST_ONLY, ConnectionState.TEST_ONLY),
        (
            AccountState.PENDING_APP_REVIEW,
            ConnectionState.WAITING_FOR_PLATFORM_APPROVAL,
            ConnectionState.WAITING_FOR_PLATFORM_APPROVAL,
        ),
        (AccountState.PERMISSION_MISSING, ConnectionState.SCOPE_MISSING, None),
        (AccountState.EXPIRED, ConnectionState.EXPIRED, None),
        (AccountState.REVOKED, ConnectionState.REVOKED, None),
        (AccountState.DISCONNECTED, ConnectionState.DISCONNECTED, None),
    ],
)
def test_every_channel_uses_one_set_of_connection_states(
    state: AccountState, facebook: ConnectionState, tiktok: ConnectionState | None
) -> None:
    # None: the same state as Facebook. "connected" means the account is fine but this app does
    # not send to its channel yet (TikTok); Facebook, Instagram, Threads and LinkedIn are
    # "ready".
    tiktok = facebook if tiktok is None else tiktok
    available = facebook in {ConnectionState.READY, ConnectionState.TEST_ONLY}

    for network in (Network.FACEBOOK, Network.THREADS, Network.LINKEDIN):
        assert connection_state(state, RECORDS[network]) is facebook, network
        assert publishing_available(state, RECORDS[network]) is available, network
    assert connection_state(state, RECORDS[Network.TIKTOK]) is tiktok
    assert publishing_available(state, RECORDS[Network.TIKTOK]) is False


def test_publishing_is_available_only_where_the_publish_flow_sends() -> None:
    # The registry and POST /publications must agree, so publishing_available is never a promise
    # the publication flow cannot keep.
    assert {channel.value for channel in PUBLISHING_CHANNELS} == {
        network.value for network in PUBLISH_FLOW_NETWORKS
    }
    for network, record in RECORDS.items():
        status = channel_status(record)
        read = channel_read(record)
        assert read.publishing_available is (status is ChannelStatus.READY), network
        assert read.version == record.version
        if not read.publishing_available:
            assert read.status_reason
            assert read.publishable_content_types == []
    assert {n for n, r in RECORDS.items() if channel_status(r) is ChannelStatus.READY} == {
        Network.FACEBOOK,
        Network.INSTAGRAM,
        Network.THREADS,
        Network.LINKEDIN,
    }


def test_threads_and_linkedin_offer_text_image_and_image_list_posts_only() -> None:
    # Their records enable more (video), but approvals cover text, feed image drafts and their
    # image lists (NRC-32) for them, so the flow offers those three.
    for network in (Network.THREADS, Network.LINKEDIN):
        read = channel_read(RECORDS[network])
        assert read.publishable_content_types == [
            ContentType.TEXT,
            ContentType.IMAGE,
            ContentType.MULTI_IMAGE,
        ], network
    assert publishable_types(AccountState.CONNECTED, RECORDS[Network.X]) == []


def test_x_waits_for_platform_approval_although_its_connector_is_built() -> None:
    record = RECORDS[Network.X]

    assert Network.X in WAITING_FOR_PLATFORM_APPROVAL
    assert channel_status(record) is ChannelStatus.WAITING_FOR_PLATFORM_APPROVAL
    # NRC-71 built text and text with one image. Only a TEST_ONLY account publishes (staging's
    # X_ACCESS_MODE=test_only puts the listed test accounts there); every other one waits.
    assert {rule.content_type for rule in record.formats if rule.enabled} == {
        ContentType.TEXT,
        ContentType.IMAGE,
    }
    for state in (AccountState.CONNECTED, AccountState.PENDING_APP_REVIEW):
        assert availability(state, record) is Availability.APP_REVIEW_PENDING
        assert connection_state(state, record) is ConnectionState.WAITING_FOR_PLATFORM_APPROVAL
        assert publishable_types(state, record) == []
    assert availability(AccountState.TEST_ONLY, record) is Availability.TEST_ONLY
    assert set(publishable_types(AccountState.TEST_ONLY, record)) == {
        ContentType.TEXT,
        ContentType.IMAGE,
    }
    # The registry row stays waiting in every mode; staging only changes the reason text.
    assert channel_read(record).status is ChannelStatus.WAITING_FOR_PLATFORM_APPROVAL
    test_only = channel_read(record, x_test_only=True)
    assert test_only.status is ChannelStatus.WAITING_FOR_PLATFORM_APPROVAL
    assert test_only.status_reason is not None
    assert "test X accounts" in test_only.status_reason
    assert test_only.publishing_available is False
    # An expired or revoked X account still says so first: that needs the user, not X.
    assert connection_state(AccountState.EXPIRED, record) is ConnectionState.EXPIRED
    assert record.text_max_chars == 280
    image = format_rule(record, ContentType.IMAGE)
    assert image is not None
    assert (image.max_items, image.max_bytes) == (1, 5 * 1024 * 1024)
    assert all(url.startswith("https://docs.x.com/") for url in record.evidence)
    assert channel_accounts.CAPABILITIES[AccountChannel.X].formats == []
