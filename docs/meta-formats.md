# Carousels, Stories and multi-photo posts (NRC-32)

Four more Meta formats on NRC-14's scheduler, records, attempts, pause, account backoff, approval
guard port and UNKNOWN reconciliation ([publications.md](publications.md),
[instagram-publishing.md](instagram-publishing.md), [runbook](runbooks/publication-unknown.md)).
No second scheduler. Frontend samples: `contracts/examples/meta_formats.json`.

| `content_type` | Instagram | Facebook Page |
|---|---|---|
| `multi_image` | carousel, 2-10 items, JPEG images and MP4/MOV videos mixed, all framed like the first | multi-photo post, 2-10 JPEG/PNG photos |
| `story` | Story, one JPEG image or MP4/MOV video | Page Story, one JPEG/PNG photo or MP4 video (9:16) |

Already built elsewhere: Instagram single image and Reels (NRC-15), Facebook text, image and
Page Reels (NRC-14), feed video on both (NRC-9, [feed-video.md](feed-video.md)).

## API

- `POST /publications` with `content_type: "multi_image"` takes `asset_ids` (the media in the
  order they are shown) instead of `asset_id`. 422 for one item, a repeated item, or
  `asset_ids` on any other type. `story` takes one `asset_id`.
- A Story needs a `story_image` approval, and a `story_image` approval publishes only as a Story:
  otherwise 409 `PUBLICATION_NOT_ALLOWED` with `details.reason` `CONTENT_TYPE_NOT_APPROVED`
  (BLOCKED with that code at dispatch). See [publications.md](publications.md).
- Every publication now returns `asset_ids` (one for single media, none for text); `asset_id`
  is the first item. Every attempt returns `provider_child_ids`: Instagram carousel item
  containers or Facebook unpublished photos, in item order.
- `GET /channel-accounts/{id}/capabilities`: `multi_image` and `story` are publishable on both
  networks; the `multi_image` rule has `min_items` 2 and `max_items` 10. Record versions
  `meta-v26.0-2026-12-17` and `instagram-v26.0-2026-12-17`. Accounts connected earlier show
  `capability_stale: true`, and posts scheduled under the old versions are BLOCKED
  `CAPABILITY_CHANGED` at dispatch (NRC-31's rule): approve and schedule them again.

## Checks (at scheduling and again right before sending)

Every item is checked, in the approved order, before anything is sent: lineage, media release
(must name the network), type, size and width:height. The first refusal says which item
(`details.position`, from 0). New code `MEDIA_ITEM_COUNT` (`count`, `min_items`, `max_items`).
Limits come from the capability registry: a carousel or multi-photo item also meets the
network's single image (or video) rule, so an Instagram carousel image is 8 MB and 4:5 to 1.91:1;
a Story keeps the image size limit (Instagram 8 MB, Facebook 10 MB) and its video shape (Instagram
0.1:1 to 10:1, Facebook 9:16). Stories take no caption in either API, so none is sent and caption
limits do not apply to them.

Carousel framing (Instagram only): Instagram crops every carousel item to the first item's
width:height ("Carousel images are all cropped based on the first image in the carousel, with
the default being a 1:1 aspect ratio",
developers.facebook.com/docs/instagram-platform/content-publishing, checked 3 Dec 2026, v27.0).
A crop nobody approved could cut off a disclosure, so every item must have the first item's
width:height within 1% (pixel rounding, e.g. 1080x1350 and 1080x1349); otherwise the carousel is
refused with `CAROUSEL_MIXED_FRAMING` (`position`, `width_px`, `height_px`, `first_width_px`,
`first_height_px`): 409 at scheduling, BLOCKED before sending, nothing sent. Videos count too.
We reject rather than approve the final crops: the approval covers the files as uploaded, and we
do not render Instagram's crop. Facebook multi-photo posts may mix framing: the Page photo
reference (developers.facebook.com/docs/graph-api/reference/page/photos/) says Facebook resizes
photos for display and says nothing about cropping them to the first one.

The approval must cover the items in the same order: the clearance's `asset_ids` must equal the
publication's (`APPROVAL_MISMATCH` otherwise). Set the version's images first with
`PUT /creatives/{id}/media-items`, validate each image, then approve: the manifest lists them in
`assets` and the clearance carries exactly those ids in that order ([approvals.md](approvals.md),
carousels). Reordering, adding or removing an image after approval makes it stale
(`APPROVAL_NOT_FRESH`, `ASSET_CHANGED`). Images only: a carousel video item has no image run to
approve, so a list holds images.

The approval guard runs twice per send: with the other checks, and again on a fresh clock after
the preparatory calls (item containers, carousel container, quota, unpublished photo uploads,
Story upload) and right before `publish_requested_at` is committed, on every path here and on
NRC-15's. An approval that expired or was withdrawn meanwhile is BLOCKED with the guard's code
(`APPROVAL_NOT_FRESH`): no mark, no visible call.

## Flow and crash safety

Instagram carousel: one item container per item (`is_carousel_item`, video items
`media_type=VIDEO`), each id committed before the next call; every item polled until FINISHED
(the publication stays SUBMITTING `INSTAGRAM_CONTAINER_IN_PROGRESS`); then the `CAROUSEL`
container (`children` in order, the caption), committed; then NRC-15's path: status FINISHED,
quota (a carousel is one post), `publish_requested_at` committed, `media_publish`, media id and
permalink read back. An item in ERROR is FAILED `INSTAGRAM_CAROUSEL_ITEM_FAILED`
(`details.position`); an item refused at creation is FAILED `PROVIDER_REJECTED`; either way the
carousel is never created, so nothing is published. Expired items or carousel container are
made again.

Instagram Story: one container `media_type=STORIES` with `image_url` or `video_url`, then the
same status, quota, mark and publish as a single image.

Facebook multi-photo: each photo `POST /{page}/photos published=false`, id committed; then
`publish_requested_at`; then one `POST /{page}/feed` with `attached_media[n]={"media_fbid": id}`
and the caption; confirmed by `GET /{post}`.

Facebook Page Story: photo uploaded unpublished (or `video_stories` start plus the hosted file
upload to rupload, as for Reels), its id committed as `provider_media_id`; then the mark; then
`photo_stories` (or `video_stories` finish). Confirmed from `GET /{page}/stories` by post id, or
by the photo/video id when the answer was lost.

Restarts: before the mark, a restarted worker re-runs every check (approval guard, publish gate,
every item, token) and goes on with the recorded ids; nothing is made twice. After the mark it is
UNKNOWN and looked up (Instagram container, Story media id), never sent again; a lost Facebook
multi-photo answer has no id that leads to the post, so it stops for a person (runbook). A
certain refusal of the visible call lifts the mark and keeps the recorded items.

Tests that fail if a guard is removed (checked by removing each): item ids committed one by one
(`test_a_restart_between_carousel_items_resumes_with_the_recorded_items`,
`test_a_restart_during_photo_uploads_resumes_and_posts_once`), every item checked
(`test_an_item_that_stops_passing_after_scheduling_blocks_the_whole_carousel`), the mark before
the visible call (`test_a_crash_after_the_publish_mark_is_never_posted_again`), approved order
(`test_the_approval_must_cover_the_items_in_the_same_order`), a failed item stops the carousel
(`test_a_carousel_item_in_error_fails_the_post_and_publishes_nothing`), mixed framing refused
(`test_a_carousel_with_mixed_framing_is_refused_at_scheduling`,
`test_mixed_framing_found_before_sending_blocks_the_carousel`), the approval rechecked before
each mark (`test_a_carousel_whose_approval_expires_before_the_mark_is_not_published`,
`test_an_instagram_story_whose_approval_expires_before_the_mark_is_not_published`,
`test_a_multi_photo_post_whose_approval_expires_during_uploads_is_not_posted`,
`test_a_page_story_whose_approval_expires_before_the_mark_is_not_posted`). All in
`tests/test_meta_formats.py`.

## Graph API (pinned `META_GRAPH_VERSION=v26.0`; v27.0 is current, these calls are the same)

| Step | Call |
|---|---|
| IG carousel item | `POST /{ig-user}/media` `image_url` or `media_type=VIDEO` + `video_url`, `is_carousel_item=true` |
| IG carousel | `POST /{ig-user}/media` `media_type=CAROUSEL`, `children=<ids>`, `caption` |
| IG Story | `POST /{ig-user}/media` `media_type=STORIES`, `image_url` or `video_url` |
| FB unpublished photo | `POST /{page}/photos` `url`, `published=false` |
| FB multi-photo post | `POST /{page}/feed` `message`, `attached_media[n]` |
| FB photo Story | `POST /{page}/photo_stories` `photo_id` |
| FB video Story | `POST /{page}/video_stories` `upload_phase=start`, rupload `file_url`, `upload_phase=finish` + `video_id` |
| FB Story check | `GET /{page}/stories` (`post_id`, `status`, `media_id`, `url`) |

Facts used (docs checked 2 Dec 2026): Instagram carousels take up to 20 items, images and videos
mixed, cropped to the first item's ratio, captions on the carousel only, one post against the
quota, 400 containers per account per 24 h; Story video MP4/MOV 3-60 s, 100 MB; Facebook
unpublished photos are deleted after 24 h if unused, Meta states no multi-photo maximum; Page
Story photo JPEG/PNG 10 MB, video MP4 9:16 3-60 s, and the media must not have been used in a
published post. The cap stays at 10 items (2-10, as agreed in review) although Meta now takes
20; raising it is a registry change. Rechecked 3 Dec 2026: the content-publishing page still says
"Carousels are limited to 20 images, videos, or a mix of the two" and "Carousel images are all
cropped based on the first image in the carousel" (examples on v27.0); the Page photo reference
documents resizing for display, not cropping.

- developers.facebook.com/docs/instagram-platform/content-publishing/
- developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
- developers.facebook.com/docs/graph-api/reference/page/photos/
- developers.facebook.com/docs/graph-api/reference/page/feed
- developers.facebook.com/docs/page-stories-api

## Setup

Migration `46b9077ad6c3` (after NRC-37's `abf5b951f8f1`): table `publication_items` (RLS
ENABLE + FORCE, `tenant_isolation`; `marketing_app` SELECT, INSERT; `marketing_worker` SELECT) and
`publication_attempts.provider_child_ids`. Rollback: `alembic downgrade abf5b951f8f1` drops both;
posts already live stay live. `PUBLISHING_MODE=simulator` simulates the new calls too.

## Simulated and pending

- **Simulated:** all tests use the fake Instagram and Facebook Graph (`tests/publication_world.py`)
  and `httpx.MockTransport`; nothing was sent to a real account.
- **Pending, needs Meta access (Vishnu: Meta app and test accounts; Prabhu: staging secrets):**
  a real carousel (image + video), Instagram image and video Story, Facebook multi-photo post and
  photo/video Page Story on test accounts, with redacted traces; confirming the
  `GET /{page}/stories` fields and that a story `post_id` matches, and the carousel video item
  limits (the reference states none).
- **Approvals (done):** the manifest approves an ordered image list (`assets`), so carousels and
  multi-photo posts publish through the real guard (`tests/test_carousel_approvals.py`). Most
  tests here still use a fake guard that clears several items, including video items, which the
  approval list does not take yet.
- **Separate story, not in NRC-32:** removing an already-live post (agreed in review). Instagram
  would need `instagram_manage_contents`, which we do not request.
- **Not built:** Facebook long video, approving Instagram's final crops (mixed framing is refused
  instead, see Checks).

## Instagram images (NRC-15)

Every Instagram image, a carousel item or a Story too, must be one this service encoded: a
generated image or an upload's Instagram copy from `POST /creatives/{id}/media` (a baseline JPEG
attached to the version). An upload as uploaded is refused `MEDIA_NOT_INSTAGRAM_READY` with its
`position`. Videos are sent as uploaded. An Instagram `story_image` creative (9:16 JPEG) is
published with `content_type: "story"`, like a Facebook `story_image` creative.

## Facebook text posts (NRC-14)

A creative with `post_format: "text"` (Facebook only; an Instagram one is a 422) has no image:
image generation is refused (`GENERATION_NOT_ELIGIBLE`, `FORMAT_NOT_ALLOWED`) and so is
attaching media (`MEDIA_ATTACH_NOT_SUPPORTED`). It is approved on its brief and caption runs
(`CAPTION_MISSING` without a caption) and published with `content_type: "text"` and no
`asset_id`: `POST /{page}/feed` with the caption as `message`. Any other content type for it, or
`text` for an image creative, is `CONTENT_TYPE_MISMATCH`. Link fields follow `feed_image`
(headline, call to action and destination URL together or none), and like an image post the
link is not sent yet, so a version with one is refused at publishing
(`APPROVAL_PLACEMENT_MISMATCH`).
