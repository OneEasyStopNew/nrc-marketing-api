# Video validation: what the frontend needs

Sample responses are in `nrc9.json` (synthetic, checked against the API schemas by
`tests/test_contract.py`). Video validation checks an uploaded video's speech, on-screen text and
scenes against the study's policy, with the time each finding happens. It samples frames; it is
never an all-frame check, and a person reviews anything unresolved.

## Flow

1. `POST /v1/marketing/validations` with `input_kind: "video"`, the `creative_id`,
   `creative_version`, the video's `asset_id` and an `Idempotency-Key`. Answers `202` with
   `ValidationAccepted` (`state` is `QUEUED`, or `SUCCEEDED` when an equal finished check is
   reused). `job_id` equals `validation_run_id`. `asset_id` is required for `video` and `image`
   and not allowed for other kinds (422).
2. Poll `GET /validations/{validation_run_id}` until `state` is `SUCCEEDED` or `FAILED`. A video
   takes longer than an image: poll gently and show progress as "checking", not a percentage.
3. `SUCCEEDED` has an `outcome` (`PASS`, `FAIL`, `NEEDS_REVIEW`), the `gates`, a result per rule,
   `findings`, `coverage_gaps` and `video_coverage`. A rule result can be `UNABLE_TO_ASSESS`
   (something could not be examined); the run's `outcome` is then `NEEDS_REVIEW`, never `PASS`.
   `FAILED` means the video could not be checked at all; there is no result, so offer a new check.

Errors on the POST: `404` for a video that is not of this creative's study or that you cannot see;
`422 UNSUPPORTED_MEDIA` (with `details.reason`, one of the upload rejection codes) for a video
that breaks today's limits; `429` when too many video checks are queued or a tenant used its daily
number of them (retry later); `409` for an `Idempotency-Key` reused with a different body; `501`
while video validation is switched off for the environment.

## Showing a finding in time

- A finding's `video` object has `start_ms` and `end_ms`: milliseconds from the start of the
  original file. Seek the player to `start_ms`; do not convert them to frame numbers.
- `video.source` is `OVERLAY` (on-screen text), `AUDIO` (speech) or `VISUAL` (a scene). An `AUDIO`
  finding has `transcript_text`, the words spoken. An `OVERLAY` finding read by OCR has `region`,
  fractions (0 to 1) of the frame with a top-left origin; a `VISUAL` finding has none, so don't
  draw a box.
- `frame_ms` lists the sampled frames nearest the finding.
- A finding without a `video` object has no known time. Show it in an "unlocalised" list, not at
  zero.
- `video` and `video_coverage` are omitted (not `null`) on image and text runs: check the key,
  not a null.

## What was and was not examined (`video_coverage`)

- Show `sampling_note` with every video result. `frames` says how many frames were sampled and
  read; `unreadable_spans` and `unexamined_spans` are stretches nobody looked at.
- `audio.status` is a closed set: `PROCESSED`, `NO_AUDIO` (a silent video is valid and does not
  block a PASS), `LANGUAGE_NOT_SUPPORTED`, `LANGUAGE_UNVERIFIED`, `TRANSCRIPT_FAILED`,
  `AUDIO_UNDECODABLE`. The last four mean the speech was not checked. `LANGUAGE_UNVERIFIED` means
  the words were not sure enough to confirm a supported language and the language check did not
  settle it.
- A video's `coverage_gaps[].reason` for incomplete coverage reads `The video's coverage is
  incomplete (CODE: detail).` Read the code between `(` and `:`: `TRANSCRIPT_FAILED`,
  `LANGUAGE_NOT_SUPPORTED`, `LANGUAGE_UNVERIFIED`, `AUDIO_UNDECODABLE`, `NO_FRAMES`, `OCR_FAILED`, `UNEXAMINED_SPANS`.
- `disclosure` is null when the study needs no disclosure wording. Otherwise it shows how long the
  wording was on screen (`lower_ms` to `upper_ms`, because frames are sampled), its contrast and
  text height, each `MET`, `BELOW_VALUE`, `UNDETERMINED`, `MISSING` or `NOT_CHECKED`.
- `disclosure.value_source` is `DEMO` until NRC approves the values (visible time, contrast, text
  height). A shortfall against demo values is `NEEDS_REVIEW`, never `FAIL`, and creates no finding:
  the numbers are only in `video_coverage.disclosure`. Label them "demo values" in the UI.

## Failures that need no client code

Provider or configuration faults (for example `VIDEO_PROVIDER_CONFIG`) fail the job on the server
side. The client sees `state: FAILED` with no result; the safe response is to offer a new check
and tell support if it repeats. The error codes are not part of the run document.

`VIDEO_COST_ABOVE_LIMIT` is the same kind of failure: the estimated cost of checking the video is
above the per-video-minute limit, so no provider was called, nothing was billed and the job is not
retried. The client sees `state: FAILED` with no result; offering the same video again gives the
same answer, so offer to check a shorter clip or tell support.
