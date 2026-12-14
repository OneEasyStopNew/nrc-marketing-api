# Video post format: what the frontend needs

Sample responses are in `nrc9-video-format.json` (synthetic, checked against the API schemas by
`tests/test_contract.py`). Video validation itself (findings with times, coverage) is in `nrc9.md`.

## The format

- `post_format: "short_video"` is a Reel on Facebook and on Instagram. `GET /capabilities` lists it
  per channel with `media_kind: "video"`, `mime_type: "video/mp4"` and the channel's
  `min_duration_seconds` / `max_duration_seconds` (Facebook 3 to 90, Instagram 3 to 900).
  Image formats show `media_kind: "image"` and null durations.
- A Reel takes no link fields (`headline`, `destination_url`, `call_to_action`): they come back
  as `not_on_channel`.
- Nothing is generated for a video format: upload the video (`POST /assets/uploads`, see
  `uploads.md`), then name it.

## The draft

- `video_asset_id`: the uploaded mp4 of the creative's study. It must fit the channel's rule
  (length, width:height). A refusal is `422 VALIDATION_FAILED` on `video_asset_id` with type
  `video_not_accepted` and a readable `msg`. A video you cannot see, of another study, or an image
  is `404`; an archived one is `409 ASSET_ARCHIVED`.
- `video_script`: optional, up to `text_limits.video_script_max_chars` (4000).
- On an image format both fields are refused with type `not_on_format`, and `image_text` is
  refused the same way on a video format.
- Editing keeps the video unless the PATCH names another one (or `null`).

## Approval

- The manifest's `asset` is the chosen video, with `duration_ms` (only video assets have it), and
  `content.script` is the script.
- Validate the video with `POST /validations` (`input_kind: "video"`, `asset_id`); the run then
  shows in `validation_runs`.
- Blockers: `VIDEO_MISSING` (no video named), `VIDEO_NOT_VALIDATED` (no current video run of
  exactly this file), or the usual `VALIDATION_FAILED` / adjudications with `input_kind: "video"`.

## Publishing

Scheduling and sending re-check the video's validation. A refusal is
`409 PUBLICATION_NOT_ALLOWED` (or a `BLOCKED` publication at send time) with reason
`VIDEO_NOT_VALIDATED` and `details.status` one of `NOT_VALIDATED`, `VALIDATION_FAILED`,
`NEEDS_REVIEW` or `NO_ACTIVE_POLICY`. Only a `PASS` publishes; a new policy version means
validating the video again.
