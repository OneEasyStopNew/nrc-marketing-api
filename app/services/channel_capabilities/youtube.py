# YouTube channels. Connector: NRC-37 (connect, resumable upload, processing status).

from datetime import date
from typing import Final

from app.schemas.channel_capabilities import (
    CapabilityRecord,
    ContentType,
    FormatRule,
    Network,
    Operations,
    PkceSupport,
    Support,
)
from app.services.channel_capabilities.facebook import MB
from app.services.youtube_api import REQUESTED_SCOPES

# Checked 1 Dec 2026 against the pages in RECORD.evidence. The upload client
# (app.services.youtube_publishing) enforces these values.
VIDEO_MIME_TYPES: Final = ("video/*", "application/octet-stream")
MAX_FILE_BYTES: Final = 256 * 1024 * MB
MAX_DURATION_SECONDS: Final = 12 * 3600
# Longer uploads need a phone-verified channel (channels.status.longUploadsStatus = allowed).
LONG_UPLOAD_SECONDS: Final = 15 * 60
SHORT_MAX_SECONDS: Final = 180
TITLE_MAX_CHARS: Final = 100
DESCRIPTION_MAX_BYTES: Final = 5000
TAGS_MAX_CHARS: Final = 500
# Since 1 Jun 2026 videos.insert has its own quota bucket: 1 unit per call, 100 calls per day by
# default for the whole Google project (every tenant together). videos.list and channels.list
# cost 1 unit each from the 10,000-unit default bucket.
UPLOAD_CALLS_PER_DAY: Final = 100

RECORD: Final = CapabilityRecord(
    network=Network.YOUTUBE,
    display_name="YouTube channel",
    version="youtube-v3-2026-12-01-nrc37",
    api_version="YouTube Data API v3",
    verified_on=date(2026, 12, 1),
    account_types=("youtube_channel",),
    scopes=REQUESTED_SCOPES,
    pkce=PkceSupport.OPTIONAL,
    access_expiry="Access token about 1 h; refresh token (access_type=offline) until revoked, "
    "unused for 6 months, or 7 days while the Google consent screen is in Testing.",
    text_max_chars=5000,
    daily_post_cap=None,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.RESTRICTED,
            enabled=False,
            note="Community posts: pilot for select partners since 16 Nov 2026.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.RESTRICTED,
            enabled=False,
            note="Community posts only (partner pilot).",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE, support=Support.UNSUPPORTED, enabled=False
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="videos.insert, resumable. Title 100 characters, description 5,000 bytes, tags "
            "500 characters. Over 15 minutes needs a verified channel.",
            max_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=MAX_FILE_BYTES,
            max_duration_seconds=MAX_DURATION_SECONDS,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="No separate endpoint: a square or vertical upload up to 3 minutes is classified "
            "as a Short by YouTube. Eligibility is reported, Shorts placement is not promised.",
            max_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=MAX_FILE_BYTES,
            max_duration_seconds=SHORT_MAX_SECONDS,
            max_aspect_ratio="1:1",
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(content_type=ContentType.LINK, support=Support.UNSUPPORTED, enabled=False),
    ),
    operations=Operations(
        schedule=Support.SUPPORTED,
        update=Support.SUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Quota: videos.insert has its own bucket, 1 unit per call and 100 calls a day by default "
        "for the whole Google project; videos.list and channels.list cost 1 unit each from "
        "10,000 units a day. More needs the YouTube API compliance audit and a quota extension.",
        "This app sends every upload as private until the Google project has passed the API "
        "compliance audit (YOUTUBE_APP_MODE=audited). YouTube itself stopped forcing private "
        "for unverified projects on 2 Nov 2026.",
        "privacyStatus, selfDeclaredMadeForKids, containsSyntheticMedia and "
        "paidProductPlacementDetails.hasPaidProductPlacement are always sent explicitly: since "
        "2 Nov 2026 a missing privacyStatus means public, and since 16 Nov 2026 a missing "
        "hasPaidProductPlacement no longer means false.",
        "Scheduling (status.publishAt) works only for private videos; not used: the NRC-14 "
        "scheduler decides when to upload.",
        "Not built: thumbnails.set (50 units), captions.insert (400 units, broader scope), "
        "YouTube Analytics (separate API and scope), live streaming.",
        "PKCE is documented on Google's installed-app flow; this web client sends S256 too.",
    ),
    connector_ticket="NRC-37",
    evidence=(
        "https://developers.google.com/youtube/v3/docs/videos/insert",
        "https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol",
        "https://developers.google.com/youtube/v3/docs/videos",
        "https://developers.google.com/youtube/v3/docs/channels",
        "https://developers.google.com/youtube/v3/determine_quota_cost",
        "https://developers.google.com/youtube/v3/revision_history",
        "https://developers.google.com/identity/protocols/oauth2/web-server",
        "https://developers.google.com/identity/protocols/oauth2/native-app",
        "https://developers.google.com/identity/protocols/oauth2",
        "https://support.google.com/youtube/answer/15424877",
        "https://support.google.com/youtube/answer/71673",
    ),
)
