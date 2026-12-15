# Image validation: what the frontend needs

Sample responses are in `nrc8.json` (synthetic, checked against the API schemas by
`tests/test_contract.py`). Image validation checks an uploaded or generated image for prohibited
or unsupported text, wrong eligibility, a missing disclosure and misleading imagery. A person
reviews anything unresolved; it is never a claim of pixel-perfect detection.

## Flow

1. `POST /v1/marketing/validations` with `input_kind: "image"`, the `creative_id`,
   `creative_version` and the image's `asset_id`, and an `Idempotency-Key`. Answers `202` with
   `ValidationAccepted` (`state` is `QUEUED`, or `SUCCEEDED` when an equal finished check is
   reused). `job_id` equals `validation_run_id`.
2. Poll `GET /validations/{validation_run_id}` until `state` is `SUCCEEDED` or `FAILED`. While
   queued or running it returns the run with `outcome: null` and empty lists.
3. `SUCCEEDED` has an `outcome` (`PASS`, `FAIL`, `NEEDS_REVIEW`), the per-`gates` outcomes, a
   result for each rule, and the `findings` and `coverage_gaps`. `FAILED` means the image could not
   be checked at all (changed, unreadable, too large); there is no result, so ask for a new check.
4. `asset_id` and `input_hash` (the image's sha256) say exactly which image was checked. Editing
   or overlaying an image makes a new asset, so it is a new check; `is_current` stays about the
   creative version and the policy, as for text.

Errors: `404` for an asset that is not an image of this creative's study (or one generated for it)
or that you cannot see, and for another tenant's run; `429` when too many image checks are queued, or a tenant has used its daily number of them
(retry later); `409` for an `Idempotency-Key` reused with a different body; `501` while image
validation is switched off for the environment.

## Drawing the boxes

- `image_region` is `{x, y, width, height}` in fractions (0 to 1) of the stored image's original
  width and height, top-left origin. Multiply by the size you draw the image at; an image shown
  scaled or rotated keeps the same fractions (turn the overlay with the image).
- `region_source` tells how much to trust a box:
  - `ocr`: the box around the words the finding is about, read by OCR (a text finding, or a vision
    finding that quotes words OCR read). Exact for the words read; draw it as a precise highlight.
  - `model_estimate`: a vision model's guess at a picture or layout problem with no words to
    quote (for example a drawn cure or a clinician endorsement). Draw it as approximate (dashed or
    soft), and say so.
  - `null` with `image_region: null`: the finding has no place (for example a missing disclosure).
    List it beside the image instead of on it.
- `text_span` is always `null` for an image. Use `offending_excerpt` to show the words.

## Outcomes and what to show

- `FAIL`: a mandatory rule failed. Show its findings; `suggested_correction` is wording that would
  satisfy the rule, never applied for the user.
- `NEEDS_REVIEW`: nothing failed that must fail, but a person has to look. Read `coverage_gaps` and
  the `reason` of any `UNABLE_TO_ASSESS` rule. Typical reasons: text read with low confidence, a
  rule the model check could not settle, or the image's usage authorization (see below).
- Each coverage gap has a `code`: `LOW_OCR_CONFIDENCE`, `SIMULATED_OCR`, `OCR_FAILED`,
  `IMAGE_READ_FAILED`, `OCR_TOO_LARGE`, `DEADLINE_PASSED`, `MEDIA_AUTHORIZATION`,
  `SIMULATED_REVIEW`, `NO_RULES_SELECTED`, `PHRASE_AND_FACT_ONLY`, `CONTEXT_UNAVAILABLE`,
  `DEMO_STUB`. It is null on most gaps of one rule and on runs stored before codes existed.
  Branch on the code, not the text.
- `LOW_OCR_CONFIDENCE` is the only gap an approver can clear: the approval manifest lists it in
  `gap_acknowledgements_required` and the approver acknowledges it with a note after reading the
  image (docs/approvals.md, "Acknowledging a coverage gap"). When the text was not read at all
  (`OCR_FAILED`, `IMAGE_READ_FAILED`, `OCR_TOO_LARGE`, `DEADLINE_PASSED`) no rule was checked:
  validate the image again, with an image under 10 MB for `OCR_TOO_LARGE`. A run whose gap has
  `code: null` was stored before codes existed and must be validated again to be approved.
- `PASS`: every mandatory rule passed on both the text and the picture checks. It is not approval.
- Gates: `media` holds the picture rules and the authorization. An image whose usage
  authorization is missing, expired, or does not cover the creative's channel gets
  `media: NEEDS_REVIEW` and a coverage gap saying so, even when every rule passed.
- A coverage gap that says SIMULATED means a local or demo run used a labelled fake engine; it is
  not evidence.

## Not in this change

Evidence crops (thumbnails of flagged regions) and a download link for them; video (NRC-9); rewrite
suggestions for text inside an image.
