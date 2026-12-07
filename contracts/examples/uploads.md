# Client uploads: frontend guide (NRC-3, NRC-18, NRC-41)

Examples are in `uploads.json`. All data is synthetic. Images (PNG, JPEG) and videos (MP4); the
video rules are in "Videos" below.

## The flow

1. `GET /v1/marketing/assets/upload-limits`: read the accepted types, max bytes and URL lifetime
   (`image_*` and `video_*` are separate; never reuse one kind's limit for the other).
2. Hash the file in the browser with SHA-256 (`crypto.subtle.digest`). Send it as lower-case hex.
3. `POST /v1/marketing/assets/uploads`: send study, name, mime type, size, checksum and the
   authorization block. Keep `asset_id` and `upload`.
4. `PUT` the file to `upload.url`. Send exactly `upload.headers` and nothing else. The browser
   sets `Content-Length` itself, and it must equal `size_bytes`.
5. `POST /v1/marketing/assets/{asset_id}/complete`.
6. Poll `GET /v1/marketing/assets/uploads/{asset_id}` until the status is `READY` or `REJECTED`.

## Errors while uploading

- `409 UPLOAD_NOT_RECEIVED` (retryable): the PUT has not reached storage yet. Wait, then call
  complete again.
- Expired URL: the PUT fails or `upload.expires_at` has passed. Call
  `POST /v1/marketing/assets/{asset_id}/upload-url` for a new target, then PUT again.
- `409 UPLOAD_NOT_PENDING`: the upload already moved on. Read its current status and show that.
- `403 FORBIDDEN`: only the person who started the upload can complete it.
- `422 UPLOAD_NOT_ACCEPTED`: `details.field` names the bad field. Use the limits from step 1.
- `422 VALIDATION_FAILED` on `authorization.usage_authorization_ref`: the reference is a record
  id (letters, digits and `. _ : / -`, starting with a letter or digit). Surrounding spaces are
  removed; blank values and spaces inside are refused.
- `429 UPLOAD_LIMIT_REACHED` (retryable): the tenant has the most uploads in progress it may
  have. Uploads waiting for inspection count, and so do pending ones while their URL is valid.
  Show "too many uploads in progress" and let the user try again later. It is also possible for
  an upload whose URL expired, on `POST /assets/{asset_id}/upload-url` and on
  `POST /assets/{asset_id}/complete` (the file was sent but completed late). The upload stays
  pending, so calling complete again works once another upload finishes.

## Reasons and polling

- `reason.retryable: true` (for example `SCAN_UNAVAILABLE`, `STORAGE_UNAVAILABLE`): the system
  retries by itself. Keep polling and show a "still checking" state.
- `reason.retryable: false` (for example `MALWARE_DETECTED`, `TYPE_MISMATCH`): the upload is
  final. Show `reason.message` and offer a new file. Do not poll.
- `EXPIRED` with `UPLOAD_EXPIRED`: the file never arrived and the upload was cleaned up (by
  default 24 hours after its last upload URL expired). It is final: complete returns its status
  and a new URL gets `409 UPLOAD_NOT_PENDING`. Offer a new upload.
- Rejected files keep their row, reason and timestamps, but their bytes are deleted after a
  retention period (at once for malware), so a rejected upload can never be downloaded.
- `scan.simulated: true` means no real malware scan ran. Show a visible "simulated scan" label
  next to the status. Never hide it.

## Videos

- Send `mime_type: video/mp4` (see `video_types` in the limits). The same endpoints and states
  apply; the size limit is `video_max_bytes`, and a video is checked after upload, so allow for a
  longer `QUARANTINED`/`SCANNING` stage than an image.
- These are pilot limits for the first demo and staging candidate, configurable and not yet
  confirmed by NRC for production: MP4 with H.264 video and optional AAC or MP3 audio, up to
  100 MiB, 90 seconds and 60 fps; landscape up to 1920x1080 and portrait up to 1080x1920 (read
  `video_max_long_edge_px`, `video_max_short_edge_px`, `video_max_seconds`, `video_max_fps` and
  `video_max_bytes` from the limits; never hard-code them). Silent clips are valid.
- A native iPhone MOV is not accepted. Show the API's message as is: it tells the user to export
  an MP4 and upload that. Offer that hint before upload too, when the chosen file is not an MP4.
  Create answers 422 for such a type, and an MP4 with another codec or container is rejected
  after upload with `VIDEO_UNSUPPORTED_CODEC` or `VIDEO_UNSUPPORTED_CONTAINER` and the same advice.
- `width_px` and `height_px` are the picture as the viewer sees it: a landscape recording that a
  phone marked as rotated is reported as portrait.
- A READY video has `kind: "video"` and a `video` object (duration, frame rate, container, codecs,
  `has_audio`, and the tool and version that read the file). Images have `kind: "image"` and
  `video: null`. A video with no audio is valid: `has_audio: false`, `audio_codec: null`.
- `width_px` and `height_px` are the picture size, as for images.
- Rejections are final and carry a safe `reason`: `VIDEO_TOO_LONG` (see `video_max_seconds`),
  `VIDEO_UNSUPPORTED_CODEC` (H.264 video, AAC or MP3 audio only), `VIDEO_UNSUPPORTED_CONTAINER` (an
  MP4 with one picture track), `VIDEO_TOO_MANY_FRAMES` (frame rate or total frames over the limit),
  `MEDIA_TOO_LARGE` (resolution over the limit), `VIDEO_CORRUPT`. `VIDEO_INSPECTOR_UNAVAILABLE`
  is retryable: keep polling.
- Inspection also decodes the whole clip once, so a clip with damaged picture or sound data is
  rejected as `VIDEO_CORRUPT` and never becomes READY. A video can therefore stay in
  `QUARANTINED`/`SCANNING` for up to a couple of minutes.
- `GET /media` returns images by default. Ask for videos with `?kind=video`; do not assume every
  item is an image. `GET /assets/{id}` returns either kind, with `kind` and `video`.

## Using an upload on Instagram (NRC-15)

- Instagram takes one baseline JPEG frame only, so an image upload is not put on an Instagram
  post directly. Call `POST /creatives/{id}/media` with `{"asset_id": "<upload>"}`,
  `If-Match: "<current version>"` and an `Idempotency-Key`. It returns the Instagram copy
  (`asset_id`, `origin` `converted` in `GET /assets/{id}`) and `adjustments`: show those to the
  user, especially `padded` (white bars, nothing cropped) and `first_frame_only` (a phone MPO).
- The copy becomes the draft's image. Validate it, have it approved and publish it by its
  `asset_id`. The upload itself stays in the media library unchanged; copies are not listed
  there.
- Facebook posts keep using the upload's own `asset_id`.
- See `instagram_publications.json` (`media_attached_phone_photo` and the `error_attach_*`
  examples) and docs/instagram-publishing.md.

## Secrets and URLs

- `upload.url` and every `download_url` are secret. Do not log, store, cache or put them in
  analytics.
- Validate a URL is `https:` before you use it. Reject anything else.

## Authorization

- `authorization.status` is a declaration record. It is not verification of consent.
- `MISSING` and `EXPIRED` are meant to block approval and publishing. Those gates come with
  NRC-12 and NRC-14; until then, show the status so reviewers can see it.
- Do not add "consent on file" checkboxes. They are not proof. Collect
  `usage_authorization_ref` instead (the signed release or licence record ID, not the document).
- `identifiable_person` is the uploader's declaration: `yes`, `no` or `unknown`.

## Nullable fields

- `creative_id` and `creative_version` can be null in `AssetRead` and `MediaItem`. Uploads not
  tied to a draft have no creative. Handle null before showing or linking them.
- `study_id`, `name` and `authorization` are null for generated images.
- `video` is null for images and for a video still being inspected.

## Examples in uploads.json

- `upload_limits`
- `upload_created`
- `upload_quarantined`
- `upload_scanning`
- `upload_ready_simulated_scan`
- `upload_rejected_malware`
- `upload_rejected_forged_type`
- `upload_expired`
- `upload_waiting_scanner`
- `upload_authorization_missing`
- `upload_authorization_expired`
- `uploads_page`
- `ready_upload_as_asset`
- `media_page_with_upload`
- `upload_video_ready`
- `upload_video_ready_without_audio`
- `upload_video_rejected_too_long`
- `upload_video_rejected_codec`
- `upload_video_rejected_container`
- `upload_video_waiting_for_inspector`
- `ready_video_as_asset`
- `media_page_with_video`
- `error_upload_not_accepted`
- `error_upload_not_received`
- `error_upload_not_pending`
- `error_forbidden_not_uploader`
- `error_upload_limit_reached`
