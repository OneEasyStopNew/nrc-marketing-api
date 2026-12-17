# Publishing to Instagram (NRC-15)

Instagram is a second channel on NRC-14's scheduler: the same `POST /publications`, publication
records, attempts, pause, account backoff, metrics and UNKNOWN reconciliation
([publications.md](publications.md), [runbook](runbooks/publication-unknown.md)). Only a single
image and a Reel (`content_type` `image`, `short_video`); carousels and Stories are NRC-32
([meta-formats.md](meta-formats.md)). Frontend samples: `contracts/examples/instagram_publications.json`.

## What the frontend sees

- `GET /channel-accounts/{id}/capabilities` for an Instagram account: `publishable_content_types`
  `["image", "short_video"]` (since NRC-32 also `multi_image`, `story`, since NRC-9 `video`, a feed video sent as a Reel; Facebook Pages also `text`), record version
  `instagram-v26.0-2026-12-17` (NRC-32), image JPEG only, 8 MB, 4:5 to 1.91:1, caption 2,200 characters,
  30 hashtags, 20 @mentions (in the format `note`). Accounts connected before this show
  `capability_stale: true` until checked or reconnected; that does not block publishing.
- Posting one creative to Facebook and Instagram is two publications (one per account), each with
  its own attempts. One failing or being retried never touches the other.
- A Reel is `SUBMITTING` with `state_code` `INSTAGRAM_CONTAINER_IN_PROGRESS` while Instagram
  processes the video. Nothing is live then. `PUBLISHED` only after Instagram returns the media id;
  the permalink is Instagram's.
- Attempts carry `provider_container_id` and `publish_requested_at`. Set
  `publish_requested_at` means the post may be live (cancel is refused, as for Facebook).

## Approval and publish gate

Instagram posts go through the same checks as Facebook (NRC-49 wiring in main):

- Scheduling, reschedule and retry: NRC-12's approval guard for the Instagram placement (channel
  `instagram`, the Instagram account, the version's audience and site, no link), then NRC-31's
  publish gate for the scheduling user.
- Dispatch: the guard again, then the gate (`check_dispatch`), then content, media and token.
- Right before the publish mark (step 5 below) the guard runs a third time on a fresh clock.

An approval covers one placement (NRC-12). To post on Instagram, make the creative for
Instagram: `POST /creatives` with `channel` `instagram` and `post_format` `feed_image`. The
reviewer then approves that version for the Instagram account
(`GET /creatives/{id}/approval-manifest?channel_account_id=<instagram account>`, then
`POST /approvals`), the same way as a Page. A Facebook approval does not cover Instagram, and an
Instagram approval does not cover the Page: both are refused with `APPROVAL_PLACEMENT_MISMATCH`
(`fields: ["channel", "channel_account_id"]`). The same post on both networks is two creatives,
two approvals and two publications.

Instagram post formats (`GET /context` and `GET /capabilities`, `post_formats`):

| channel, post_format | size | stored as | notes |
|---|---|---|---|
| `instagram`, `feed_image` | 1:1, 1080x1080 | JPEG | published as the single image post |
| `instagram`, `story_image` | 9:16, 1080x1920 | JPEG | published as a Story (`content_type: "story"`, NRC-32) |

- 1:1 and not 4:5: every pinned image model takes 1:1, only Ideogram takes 4:5. 1080x1080 is
  inside Instagram's limits (JPEG, 8 MB, 4:5 to 1.91:1, 320 to 1440 px wide).
- Generation re-encodes the provider's image as baseline JPEG (quality 90, sRGB, no metadata,
  transparent pixels on white), so the approved and published file is the JPEG Instagram takes.
- An Instagram creative has no link: `headline`, `call_to_action` and `destination_url` are
  refused on create and edit (422, `type` `not_on_channel`; `refused_fields` in `post_formats`).
  Instagram has no link field and caption links are not clickable.
- An uploaded image goes on an Instagram post through its Instagram copy (next section). A PNG
  or wrongly shaped image that is still on an Instagram post (stored before NRC-15, or by hand) is
  refused at scheduling with `MEDIA_TYPE_MISMATCH` / `MEDIA_ASPECT_RATIO`, and an upload as it
  was uploaded with `MEDIA_NOT_INSTAGRAM_READY`, before any call to Instagram.

## Uploaded images on Instagram

Instagram takes a single baseline JPEG frame only. Phones often save MPO (two pictures in one
file) or Display P3 colour, and designers upload PNGs with transparency, so an upload is made
into the JPEG Instagram takes once, before anyone validates or approves it:

1. Upload as before (NRC-3): quarantine, scan, inspection, READY asset. The upload is never
   changed; Facebook posts keep using it as it is.
2. `POST /creatives/{id}/media` with `{"asset_id": "<upload>"}`, `If-Match: "<current version>"`
   and an `Idempotency-Key` (creator role). It reads the upload, checks its hash, converts it
   (in a worker thread, with the same pixel limit as inspection) and stores the result as a new
   asset with `origin` `converted`: its own object under `generated-images/`, `upload_id` naming
   the upload (whose release it carries), and the creative version set. That copy is now the
   version's image (`asset_id` on `GET /creatives/{id}`). The response lists what changed.
3. Image validation (NRC-8) runs on the copy (`POST /validations` with the copy's `asset_id`).
4. The approval manifest names the copy (id, checksum, stored object version) and the upload's
   release under `media_authorizations`. NRC-12 pins those; attaching another image later makes
   the approval stale.
5. `POST /publications` with the copy's `asset_id`. The worker signs a URL for that exact object
   version, so Instagram receives the approved bytes. Nothing re-encodes after approval.

Only Instagram `feed_image` versions take an attachment (409 `MEDIA_ATTACH_NOT_SUPPORTED`
otherwise): Facebook posts use uploads as they are, and Stories are NRC-32. Errors: 404 for an
upload of another study or tenant, a generated image or a video; 409 `ASSET_ARCHIVED`; 412 for an
old version; 422 `MEDIA_NOT_CONVERTIBLE` with `details.reason` (`MEDIA_TOO_SMALL`,
`MEDIA_TOO_LARGE`, `MEDIA_CORRUPT`, `MEDIA_CHANGED`); 503 when storage is down. A retry with the
same key returns the same copy and stores nothing new.

Why at attach time and not in the media worker: one upload can serve several posts and channels,
so inspection keeps the original, and the copy is made for the version that uses it, the way a
generated image is fitted to its version's format. Converting in the publish worker would send
bytes nobody approved.

Conversion rules (`app.services.media.to_baseline_jpeg`, limits from the Instagram capability
record):

| Rule | What we do | Source |
|---|---|---|
| Format | One baseline JPEG frame, quality 90, 4:2:0, no progressive or optimised pass. MPO, JPS, progressive and multi-frame inputs keep their first picture only (`first_frame_only`). | Content publishing guide: JPEG only, MPO and JPS not supported. IG User Media: format JPEG. |
| Colour | Converted to sRGB from an embedded ICC profile (Display P3, Adobe RGB) with LittleCMS (`converted_to_srgb`); CMYK, greyscale and palette images become RGB (`converted_to_rgb`); transparency is laid on white (`alpha_flattened`). A broken profile is ignored and the pixels read as sRGB. | IG User Media: colour space sRGB (Meta converts others itself, which would change what was approved). |
| Metadata | EXIF orientation applied to the pixels first (`rotated_upright`), then EXIF, ICC, XMP and comments dropped. | Not needed by Meta; keeps location data off the post. |
| Width | Over 1440 px: scaled down to 1440 keeping the ratio (`downscaled`). Under 320 px: scaled up to 320 (`upscaled`), unless that is more than 4 times, which is refused as `MEDIA_TOO_SMALL` (under 80 px wide is an icon, not a photo). | IG User Media: minimum width 320, maximum 1440 (Meta rescales outside that). |
| Shape | Outside 4:5 to 1.91:1, white bars are added to reach the nearest limit (`padded`): a 3:1 panorama becomes 1440x754, a 9:16 image 1440x1800. Never cropped, so approved text and faces stay whole; the reviewer approves the padded image. | IG User Media: aspect ratio 4:5 to 1.91:1. |
| Size | Saved at quality 90, then 85, 80 and so on down to 60 until it is at most 8 MB (`quality_reduced`); still over is `MEDIA_TOO_LARGE`. At 1440 px wide this practically never steps down. | IG User Media: 8 MB maximum. |
| Same bytes | The same upload gives the same bytes (fixed settings, integer size maths), with the same Pillow, libjpeg and LittleCMS builds. | So a replay or re-check matches the approved checksum. |

Upload types: the upload pipeline accepts PNG and JPEG (MPO included) only
(`UPLOAD_IMAGE_TYPES`), and all of them convert. WebP and HEIC are not accepted uploads, and
Pillow here has no HEIF reader, so HEIC would need a new dependency (pillow-heif) and a decision
first.

Scheduling keeps a defensive check: an Instagram image must be one this service encoded (a
generated image or an upload's Instagram copy). Scheduling reads rows, not bytes, so the encoder
is the proof that the file is a single baseline frame; an upload as uploaded is refused
(`MEDIA_NOT_INSTAGRAM_READY`), and type, 8 MB and shape are checked as before.

Migration `044192598ab8` (after `061e11e0fa9d`), no new column: the assets
`lineage_matches_origin` CHECK gains `converted` (upload_id set and not the row's own id,
creative version set, study set, no job, `image/jpeg` only), and the unique constraint on
`upload_id` becomes a partial unique index on uploaded rows. RLS and grants unchanged
(marketing_app already inserts and reads assets). Downgrade fails while converted rows exist.

Tests: `tests/test_instagram_uploads.py` (every rule above, the attach endpoint, replay, 403,
404, 409, 412, 422), `test_an_uploads_instagram_copy_is_validated_for_its_own_creative_only`
(`tests/test_image_validation_admission.py`) and, with the real guard,
`test_an_uploaded_phone_photo_is_attached_approved_and_published_on_instagram`
(`tests/test_publication_approval_e2e.py`): an MPO upload attached, validated, approved,
scheduled and published, with the object version Instagram was given checked against the
approved checksum. Facebook: `test_an_upload_still_goes_to_facebook_as_it_was_uploaded`
(`tests/test_instagram_publishing.py`).

Tests (`tests/test_publication_approval_e2e.py`, real guard):
`test_an_instagram_creative_approved_for_the_instagram_account_is_published`,
`test_an_approval_for_the_page_does_not_cover_the_brands_instagram_account`,
`test_an_approval_for_the_instagram_account_does_not_cover_the_page`,
`test_an_instagram_version_cannot_be_approved_for_the_page`,
`test_a_png_on_an_instagram_version_is_refused_at_scheduling`,
`test_a_dispatch_redirected_to_instagram_is_blocked_before_any_container`. Formats:
`test_the_instagram_feed_format_is_inside_instagrams_image_limits` and the other format tests in
`tests/test_instagram_publishing.py`, `test_an_instagram_image_is_stored_as_jpeg_at_its_format_size`
(`tests/test_assets.py`), the JPEG tests in `tests/test_media.py`, and the Instagram brief tests in
`tests/test_creative_brief.py`. With the fake guard:
`test_every_approval_check_of_an_instagram_post_is_for_the_instagram_account`,
`test_an_instagram_account_moved_out_of_the_set_after_scheduling_is_blocked_by_the_gate`
(`tests/test_instagram_publishing.py`).

## Flow (connector worker)

1. Scheduling and the dispatch checks are NRC-14's, now per network: media type, size and
   width:height from the Instagram record, the release must name `instagram` in
   `permitted_channels`, caption limits. Refusals: `MEDIA_TYPE_MISMATCH`, `MEDIA_TOO_LARGE`,
   `MEDIA_ASPECT_RATIO`, `MEDIA_NOT_AUTHORIZED`, `MEDIA_AUTHORIZATION_EXPIRED`,
   `CAPTION_TOO_LONG`, `CAPTION_TOO_MANY_HASHTAGS`, `CAPTION_TOO_MANY_MENTIONS`; a text post is
   `CONTENT_TYPE_NOT_AVAILABLE`; an account missing a permission is `ACCOUNT_NOT_PUBLISHABLE`
   (`scope_missing`).
2. SUBMITTING is committed, then the container is created from a 15-minute signed S3 URL and its
   id committed on the attempt.
3. Container status: `IN_PROGRESS` waits (poll about once a minute; FAILED
   `INSTAGRAM_CONTAINER_TIMEOUT` after `PUBLICATION_PROCESSING_TIMEOUT_SECONDS`), `ERROR` is FAILED
   `PROVIDER_PROCESSING_FAILED` with Instagram's subcode explained, `EXPIRED` is dropped and a new
   container made, `FINISHED` goes on.
4. `content_publishing_limit` for the account. Used up: QUEUED `PROVIDER_DAILY_LIMIT`, the account
   is held for `PUBLICATION_ACCOUNT_BACKOFF_MAX_SECONDS` (other accounts go on), the container is
   kept. If that makes it later than `PUBLICATION_MISSED_WINDOW_SECONDS` it becomes
   `SCHEDULE_MISSED` for a person to retry, as for Facebook.
5. The approval guard (NRC-12) runs again on a fresh clock, after the container and quota calls:
   an approval that expired or was withdrawn while the container processed is BLOCKED with the
   guard's code (`APPROVAL_NOT_FRESH`), no mark is written and `media_publish` is never sent. The
   guard holds its locks until the mark below is committed. A Facebook Reel does the same after
   its upload, before `finish_reel`.
6. `publish_requested_at` is committed, then `media_publish`. The media id is stored (PROCESSING),
   then `GET /{media}?fields=id,permalink,owner` confirms it (PUBLISHED, Instagram's permalink).
   Tests: `test_an_approval_expiring_while_the_container_processes_blocks_before_the_mark`,
   `test_a_reel_whose_approval_expires_during_processing_is_never_published`,
   `test_an_approval_still_fresh_at_the_recheck_publishes`
   (`tests/test_instagram_publishing.py`) and
   `test_a_reel_whose_approval_expires_during_the_upload_is_not_finished`
   (`tests/test_publication_worker.py`); each fails without the recheck.

Restarts: before `publish_requested_at`, a restarted worker re-runs every check (approval guard,
publish gate, content, token) and goes on with the recorded container; nothing can be live yet.
After it, the attempt is UNKNOWN (`SUBMIT_INTERRUPTED`) and looked up by the container, never
published again. A lost or ambiguous `media_publish` answer (timeout, 5xx, codes 1, 2, -1) is
UNKNOWN too: container `PUBLISHED` -> PUBLISHED (no permalink, since the media id never came
back), `ERROR`/`EXPIRED` -> FAILED, `FINISHED` stays UNKNOWN for a person (see the runbook). The
worker also checks the container before every `media_publish`, so a container Instagram already
published is confirmed, not sent again.

Instagram refusals (error subcodes) are mapped in `app/services/providers/instagram_publisher.py`:
media and caption problems (2207004, 2207005, 2207009, 2207010, 2207026, 2207040), spam (2207051)
and a restricted account (2207050) are FAILED `PROVIDER_REJECTED` with our message and
`meta_subcode`; download or server trouble is retried with backoff; 2207042 (daily limit) waits as
in step 4; 2207006, 2207008, 2207020, 2207053 drop the container so the next try makes a new one.
Code 10 or 200 is BLOCKED `ACCOUNT_PERMISSION_MISSING`, 190 `ACCOUNT_TOKEN_INVALID`.

## Graph API (Instagram API with Facebook Login, pinned `META_GRAPH_VERSION=v26.0`)

| Step | Call |
|---|---|
| image container | `POST /{ig-user-id}/media` `image_url`, `caption` |
| Reel container | `POST /{ig-user-id}/media` `media_type=REELS`, `video_url`, `share_to_feed=true`, `caption` |
| status | `GET /{container-id}?fields=status_code,status` |
| quota | `GET /{ig-user-id}/content_publishing_limit?fields=quota_usage,config` |
| publish | `POST /{ig-user-id}/media_publish` `creation_id` |
| confirm | `GET /{ig-media-id}?fields=id,permalink,owner` |

Host `graph.facebook.com`, the linked Page's token in the `Authorization` header with
`appsecret_proof`. Permissions: `instagram_basic`, `instagram_content_publish`,
`pages_read_engagement` (now requested for Instagram accounts too), and the Page task
`CREATE_CONTENT` or `MANAGE`. Specs: image JPEG, 8 MB, 4:5 to 1.91:1, 320 to 1440 px wide; Reel
MP4/MOV, H.264 or HEVC, AAC, 23-60 fps, 3 s to 15 min, 300 MB, 0.01:1 to 10:1 (9:16 suggested).
Containers expire after 24 hours. Quota: the reference example shows 50 per 24 hours, the guide
says 100; we read it per account. v27.0 is current; these endpoints did not change.

If the person's role on the Page comes through Business Manager, Meta also wants `ads_management`
or `ads_read`; organic connect does not ask for those, so give the test account a direct Page role.

Checked 1 Dec 2026 and again 7 Dec 2026 (nothing changed for these calls; the examples now use
v27.0, and the reference still says 50 per 24 hours where the guide says 100). On 7 Dec the image
specs were checked again for the Instagram post formats and the upload conversion: IG User
Media says feed images are JPEG,
8 MB, 4:5 to 1.91:1, 320 to 1440 px wide, sRGB; Story images JPEG, 8 MB, 9:16 recommended. The
content publishing guide says JPEG is the only image format and MPO/JPS are not supported:
developers.facebook.com/docs/instagram-platform/content-publishing/,
.../instagram-graph-api/reference/ig-user/media, .../ig-user/media_publish, .../ig-container,
.../ig-user/content_publishing_limit, .../instagram-graph-api/reference/error-codes,
.../reference/instagram-media.

## Setup

- `PUBLISHING_MODE=simulator` also simulates Instagram (ids start with 9100, permalinks on
  `simulated-instagram.invalid`). `live` uses the same Meta app secret and token key as Facebook.
  Without a Meta app, add a labelled Instagram account to publish to with
  `uv run python -m scripts.seed_simulated_page --tenant-id <tenant> --by <operator> --instagram`
  (local or demo with the simulator only; see [publications.md](publications.md), "Demo fallback").
- Migration `044192598ab8` (after `061e11e0fa9d`): converted assets (see above).
- Migration `061e11e0fa9d` (after `c4e8a2f61d37`): `provider_container_id` and
  `publish_requested_at` on `publication_attempts`. No new grants. Rollback:
  `alembic downgrade c4e8a2f61d37` drops them; posts already on Instagram stay.
- Media releases: `permitted_channels` now accepts `instagram`; a file showing a person needs it
  to go to Instagram.

## Simulated and pending

- **Simulated:** every test uses a fake Instagram Graph (`tests/publication_world.FakeInstagram`)
  and the adapter tests use `httpx.MockTransport`. Nothing has been sent to a real Instagram
  account.
- **Pending, needs Meta access:** a real image and Reel test publish on a test Instagram
  professional account linked to a test Page (app in development mode, the Page admin as app
  tester, `instagram_content_publish` granted), with redacted traces of container, status, quota,
  publish and permalink calls; confirming the `status` text format on ERROR and the real
  `quota_total`; Meta reaching our signed S3 URL for images and video.
- **Pending, other work:** removing a live post. Carousels and Stories are NRC-32,
  [meta-formats.md](meta-formats.md). Frontend screens: the channel picker, the hidden link
  fields on Instagram creatives, and "use an upload" on an Instagram draft that calls
  `POST /creatives/{id}/media` and shows the copy with its `adjustments` (Praneeth). Attaching
  uploads to Facebook versions is not built (Facebook posts name the upload directly).
