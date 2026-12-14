# Human approvals (NRC-12)

A reviewer approves the exact version they looked at. The approval is bound to a hash of
everything that would be published, and any later change makes it stale. Frontend samples are in
`contracts/examples/approvals.json`.

## Flow

1. `GET /creatives/{id}/approval-manifest?channel_account_id=<account>` (any reader). Returns
   the manifest for that account, its `manifest_sha256`, `blockers`, `adjudications_required`,
   `gap_acknowledgements_required` and `latest_sequence`. Without an account the manifest has
   `PLACEMENT_MISSING`.
2. `POST /approvals` (reviewers only, `Idempotency-Key`). Body: `creative_id`,
   `creative_version`, `channel_account_id` (the same account), `manifest_sha256`, `decision`
   (`APPROVE`, `REJECT`, `REQUEST_CHANGES`), `reason`, `adjudications`,
   `gap_acknowledgements`, `expected_sequence` (= `latest_sequence`), and on APPROVE the
   optional `post_for_ad` and `irb` (see below).
3. `GET /creatives/{id}/approvals`. History, newest first, and the effective state.

The server rebuilds the manifest itself, under a lock on the creative row and a shared lock on
the study. Nothing the client sends counts as evidence: the hash only proves the reviewer saw
what the server has now.

| Refusal | When |
|---|---|
| 404 | creative or version not visible to the caller (other tenant, guessed id), or a channel account the reviewer can't use (unknown, other tenant, not in their groups, not connected, other channel) |
| 403 `FORBIDDEN` | role without `approval:decide` (creator, admin, policy admin, publisher) |
| 403 `SELF_APPROVAL_NOT_ALLOWED` | the approver wrote any version up to this one or generated its image (not in one-person mode, below) |
| 409 `APPROVAL_MANIFEST_MISMATCH` | the hash differs from the manifest built now (also: loaded for another account) |
| 409 `DECISION_CONFLICT` | `expected_sequence` is not the latest decision; `details.current_sequence` |
| 409 `APPROVAL_NOT_ALLOWED` | blockers (`PLACEMENT_MISSING` when APPROVE names no account), or adjudications or gap acknowledgements missing or not allowed (`details.missing_adjudications`, `invalid_adjudications`, `missing_gap_acknowledgements`, `invalid_gap_acknowledgements`) |
| 409 `AD_DETAILS_CONFLICT` | the same decision is already recorded with other post-for-ad or IRB details (see below) |
| 422 `VALIDATION_FAILED` | bad body, including the post-for-ad rules below |

The same approver sending the same decision on the same manifest again gets the recorded one back
(`Idempotent-Replayed: true`), so a double click records one decision.

## One-person mode (NRC-65)

A tenant run by one person (NRC: Edwin, decided 7 Dec) can have one-person mode turned on by an
operator (`scripts/set_one_person_mode.py`; the API cannot change it). Then a login holding every
role (`acts_alone: true` in `GET /context` and per membership in `GET /me`) may approve a version
they wrote or generated. A login with fewer roles is still refused with
`SELF_APPROVAL_NOT_ALLOWED`, and tenants without the mode keep the rule above. The decision's
`permission_policy` records it: `separation_required: false`, `one_person_mode: true` and
`self_approved: true`. Both new keys are `false` on decisions recorded before NRC-65.

## Post for ad and IRB approval

On APPROVE the screen asks "Post for ad?". If yes, the reviewer may fill an IRB approval
block. Both are stored on the approval row, next to `approver_sub` and `creative_version`, so they
belong to that reviewer and that exact version.

- Request: `post_for_ad` (optional, default `false`) and `irb` (optional): `reference`, `board_name`,
  `approval_date` (`YYYY-MM-DD`), `note`, each optional. Today's web sends neither and keeps
  working.
- Response: every decision (`POST /approvals`, `GET /creatives/{id}/approvals`) has `post_for_ad` and
  `irb` (null when no detail was given). The review queue (`POST /approvals/search`) has
  `post_for_ad` of the latest decision.
- Text is trimmed; a blank field is stored as null. The reference is free text, no format check.
  Limits: reference and board name 200 characters on one line, note 2000.
- Refused with 422 `VALIDATION_FAILED`: `irb` without `post_for_ad: true`; `post_for_ad: true` (or `irb`)
  on REJECT or REQUEST_CHANGES; an invalid date (only `YYYY-MM-DD`, a real calendar day); an
  `approval_date` after the review date (`loc: body.irb.approval_date`, type
  `irb_date_in_future`). The review date is the UTC date at which the decision is recorded (the
  request time), so an IRB approval dated today is fine.
- It never blocks an approval and is outside the policy bundle and the manifest: the manifest,
  blockers, adjudications and `manifest_sha256` are the same with or without it. Publishing
  ignores it.
- Replay: the same decision on the same manifest with the same post-for-ad answer and IRB details
  (after trimming) is replayed as above. With other details, including leaving them out, it is
  409 `AD_DETAILS_CONFLICT` (`details.approval_id`, `details.recorded`): decisions are never
  changed, and new details are never dropped silently. The same `Idempotency-Key` with another
  body is 409 `IDEMPOTENCY_KEY_REUSED`, as for any field.
- A new version makes the old approval stale as usual. Its IRB details stay on the old row; the
  new version's approval has only what its reviewer sends.
- Database: two checks on `approvals`: only an APPROVE can be `post_for_ad`, and IRB columns are null
  unless `post_for_ad`. Migration `b5d2e8a4c6f1`; earlier approvals read as `post_for_ad: false`.

## States

```mermaid
stateDiagram-v2
    [*] --> NOT_REVIEWED
    NOT_REVIEWED --> APPROVED: APPROVE (no blockers, adjudications complete)
    NOT_REVIEWED --> REJECTED: REJECT
    NOT_REVIEWED --> CHANGES_REQUESTED: REQUEST_CHANGES
    APPROVED --> STALE: any change below, expiry, or a later decision
    STALE --> APPROVED: new APPROVE on the current manifest
    REJECTED --> APPROVED: creator edits, reviewer approves the new version
    CHANGES_REQUESTED --> APPROVED: creator edits, reviewer approves the new version
```

`effective.next_action`: `DISPATCH` (fresh approval), `REVIEW` (nothing blocks the current
version), `RESOLVE_BLOCKERS`, or `REVISE` (the current version was rejected or sent back).

## Manifest (`approval-manifest-v1`)

Hash: SHA-256 of the manifest as JSON with sorted keys, no whitespace, UTF-8, no NaN.

| Section | Fields |
|---|---|
| `creative` | id, version, `authors` (version writers and image generator) |
| `content` | prompt, caption, language, `script` (null: no video yet) |
| `placement` | channel, post_format, `channel_account_id` (the reviewer's choice), and the version's `audience`, `site` and `destination_url` (NRC-2 brief, #32) |
| `asset` | id, checksum, S3 version id, mime type, size, width, height |
| `study` | study id, pinned snapshot id and version |
| `policy` | active bundle id and version |
| `validation_runs` | per required kind, the newest succeeded run that is current (active policy, input_hash of the content now), else the newest succeeded one: id, outcome, input_hash, policy version |
| `media_authorizations` | upload id, identifiable person, authorization ref, channels, expiry (empty: see below) |

### Carousels and multi-photo posts (NRC-32)

A feed_image version on Instagram or Facebook may list 2 to 10 images in the order they are shown:
`PUT /creatives/{id}/media-items` (If-Match: the current version) with `asset_ids`, read back with
`GET /creatives/{id}/media-items`. Each image is one of the version's own (generated for it, or an
upload's Instagram copy attached to it) or, on Facebook only, an uploaded image of the study. The
list is stored as insert-only revisions (`creative_media_items`, migration `768b63092bd8`); the
same list sent again changes nothing. Refusals: 409 `MEDIA_ITEMS_NOT_SUPPORTED`
(`details.reason` `POST_FORMAT`, `MEDIA_ITEM_COUNT` with count/min/max, `MEDIA_TYPE_MISMATCH`
with position), 409 `ASSET_ARCHIVED`, 404 for an image the version can't list
(`details.asset_ids`), 412 for an old version, 422 for one image or a repeat.
To fill a picker, `GET /media?creative_id=...` lists only that draft's images (generated or uploaded
for it; add `creative_version` for one version's generated images, 422 without `creative_id`); a
creative of another tenant or of a study you can't see gives an empty page.

With a list, the manifest adds `assets` (the images in order; `asset` is the first of them) and
holds one image run per image in `validation_runs`, in the list's order, each with `asset_id`.
Every image needs its own current image run, judged like a single image (same asset, checksum and
stored version, active policy); a missing or stale one blocks with `IMAGE_NOT_VALIDATED` and the
image's `asset_id` and `position` (from 0). `MEDIA_ITEMS_NOT_SUPPORTED` blocks a list the
network's multi_image rule does not take (count, or an image type). For several accounts
(NRC-68), every other network must take the whole list too (`ACCOUNT_FORMAT_NOT_SUPPORTED`).
Threads and LinkedIn accounts (NRC-34, NRC-36) take a list as a carousel or multi-image post; their
own rule's count, image types and sizes give `MEDIA_ITEMS_NOT_SUPPORTED` with that account's
`channel_account_id` (and `asset_id` and `position` for one image). X takes no list.

Archived images: like a draft's current single image, an image in a draft's current list can't be
archived (409 `ASSET_IN_USE`, `details.creatives`); change the list first. If one is archived
anyway (an older event), the gate blocks with `ASSET_ARCHIVED` and its `asset_id` and `position`.

Review queue and drafts list (`app.services.review_status`): a version with a list waits for
review only when every image in its current list has a run that clears it now (the gate's rule,
`approval_gate.current_image_run`) and that image's newest such run did not `FAIL`. One unchecked
image keeps it out of the queue (`NOT_SUBMITTED` in the drafts list), and runs of images no
longer in the list are ignored. An approval of a list stays `APPROVED` in both lists while the
current list holds the same images in the same order (the gate's `ASSET_CHANGED`), and shows
`STALE` once it changes. Versions without a list are judged as before.

Hash stability: `assets`, a run's `asset_id` and a blocker's `asset_id`/`position` are left out
(not null) when unused, so a single-image manifest serializes and hashes exactly as before and
`manifest_schema` stays v1 (v2 only for several accounts).

Validation-only posts (NRC-40) use `approval-manifest-client-v1`: `prompt` and the snapshot id
are null, `validation_runs` is empty, and `validation_report` holds the passing report (id,
content hash, state, outcome, policy and snapshot versions, run ids). The report replaces the
per-run rules; see `validation-only.md`. v1 manifests hash exactly as before (the field is
left out when null).

## Gate rules

- The version is the current one; the study is recruiting and has no newer snapshot than the one
  the version pinned; the tenant has an active policy. "Recruiting" is the latest snapshot's
  status read against its approved window at the time of the check (NRC-2's
  `recruitment_phase`): an end date that has passed (the end instant counts as passed) or a start
  date still ahead blocks with `STUDY_CLOSED` even while the stored status says `recruiting`. A
  bound the source did not give does not limit the window (open-ended or unknown).
- Brief always, caption when there is one, image for `feed_image` and `story_image` (Facebook or
  Instagram; Story images since NRC-32): each
  needs a stored succeeded run of this version against the active policy version, with
  `input_hash` equal to the text now
  (`sha256("kind:text")`) or, for the image, the asset's `checksum_sha256` and the same asset id
  and stored version (`s3_version_id`): equal bytes in another asset, or another stored version
  of the asset, do not count, and an image without a stored version is never cleared. No run:
  `VALIDATION_MISSING` / `IMAGE_NOT_VALIDATED`. Wrong policy or hash: `VALIDATION_STALE` /
  `IMAGE_NOT_VALIDATED`. No image: `IMAGE_MISSING`.
- A Facebook `text` post (NRC-14) has no image: brief and caption runs only. Its caption is the
  whole post, so a `text` version without one is blocked with `CAPTION_MISSING` and never waits
  in the review queue (it shows there as "Facebook · Text post" once it has one).
- Outcome `FAIL`, or any mandatory rule `FAIL`: `VALIDATION_FAILED`. Never adjudicable.
- Mandatory `UNABLE_TO_ASSESS`: `RULE_UNABLE_TO_ASSESS`. Never adjudicable (missing evidence).
- `NEEDS_REVIEW` rules and failed optional rules must each be adjudicated: `validation_run_id`,
  `rule_id`, a reason of at least 20 characters, optional evidence. Adjudicating anything else
  is refused (`invalid_adjudications`); there is no general override.
- An outcome stricter than the rule results give (e.g. `NEEDS_REVIEW` with every rule passed, or
  no outcome): `VALIDATION_UNRESOLVED`.
- A coverage gap that names no rule, or a rule the run has no result for (no policy context, no
  rules selected, a simulated model check): `VALIDATION_INCOMPLETE`. Never adjudicable, with one
  exception: a gap that asks a person to read the image (see "Acknowledging a coverage gap"). A
  gap on an optional rule with a result is only a warning.
- Brief and caption runs are stored by the validation worker (NRC-7, `POST /validations` answers
  202 and the worker stores the run). Until it has, the kind is `VALIDATION_MISSING`. A run
  queued under an older policy and stored later does not hide the current one.
- Uploaded media with a person (or unknown): needs an authorization ref, a channel it covers and
  an unexpired authorization.
- Placement: an approval covers one channel account. APPROVE without `channel_account_id`:
  `PLACEMENT_MISSING`. The account is part of the hashed manifest, so approving for another
  account needs a new decision (which supersedes the old one).
- The account must be on the version's channel. A version made for Instagram (`channel`
  `instagram`, NRC-15) is approved for an Instagram account, a Facebook version for a Page. One
  approval never covers both: posting the same idea on both needs one creative per channel, each
  approved for its own account.

## Acknowledging a coverage gap

Some image runs are `NEEDS_REVIEW` only because OCR read a few words below the minimum confidence
(`OCR_MIN_WORD_CONFIDENCE`, default 80). Every rule ran on the text read, the vision model saw the
image itself, and the gap asks a person to read the image. The approver does that and
acknowledges the gap; nothing else about the gate changes.

The gap's `reason` is written for the creator, so it avoids "OCR" and "confidence" and carries
only the number of words, never the words (the text read is stored but never returned or logged).
It says how many words could not be read clearly ("1 word" or "N words"), that this is usually
small, blurred or background text (clothing, screens, signs) whose checks could not be completed,
and what to do: look at the image; if the unclear text is only background decoration and says
nothing about the study, who can join, results or payment, send it for review; if it could say
something that matters, regenerate. For example:

> 2 words could not be read clearly. This is usually small, blurred or background text, such as
> on clothing, screens or signs, and the checks could not be completed for those words. Look at
> the image. If the unclear text is only background decoration and says nothing about the study,
> who can join, results or payment, send it for review. If it could say something that matters,
> regenerate the image.

Each coverage gap has a `code`, set where the gap is made. Which ones an approver may acknowledge:

| Code | Acknowledgeable | Why |
|---|---|---|
| `LOW_OCR_CONFIDENCE` | yes | the rules and the vision model ran; a person reading the image is the check the gap asks for |
| `SIMULATED_OCR`, `SIMULATED_REVIEW`, `DEMO_STUB` | never | a simulator is not evidence |
| `OCR_FAILED`, `IMAGE_READ_FAILED`, `OCR_TOO_LARGE`, `DEADLINE_PASSED` | no | no text was read and no model looked at the image, so no rule was checked. Each mandatory rule blocks as `RULE_UNABLE_TO_ASSESS` with a message to validate again, or to use an image under 10 MB |
| `CONTEXT_UNAVAILABLE`, `NO_RULES_SELECTED`, `PHRASE_AND_FACT_ONLY` | no | the rules were not checked against the policy |
| `MEDIA_AUTHORIZATION` | no | the usage authorization must be fixed |
| none (`null`) | no | a run stored before codes existed: validate the image again |

- The manifest lists each acknowledgeable gap in `gap_acknowledgements_required`:
  `validation_run_id`, `input_kind`, `gap_id` (the code and the gap's place in the run, e.g.
  `LOW_OCR_CONFIDENCE:0`), `code` and `reason` (the gap's text). Show the reason next to the
  image.
- APPROVE must acknowledge every listed gap and nothing else:
  `gap_acknowledgements: [{validation_run_id, gap_id, note}]`, the note at least 20 characters
  (what the reviewer checked). Missing or unknown items: 409 `APPROVAL_NOT_ALLOWED`.
- All or nothing: a run with any other uncovered gap keeps `VALIDATION_INCOMPLETE` and
  `VALIDATION_UNRESOLVED`, even with its unclear-words gap acknowledged. Only when every
  uncovered gap of a run can be acknowledged are neither blocker raised for it; the
  acknowledgements are required instead.
- Separation still holds: the creator, any earlier author and the image generator cannot
  approve, so they cannot acknowledge either (403 `SELF_APPROVAL_NOT_ALLOWED`).
- Recorded on the approval row (insert-only): each acknowledgement with the gap's code and text,
  the note, `acknowledged_by` (the approver) and `acknowledged_at`. They are stored in the
  approval's `adjudications` column, marked `"item": "coverage_gap"`, so no migration was needed,
  and returned as `gap_acknowledgements` on the approval and in the history.
- An acknowledgement is bound to its run. A new validation run changes the manifest, so the
  approval goes stale (`VALIDATION_CHANGED`) like any other.
- Generated creatives only. A validation-only post (`approval-manifest-client-v1`) is judged on its
  report, which blocks as `VALIDATION_UNRESOLVED` when it needs review; it has no acknowledgements.

Request body (`contracts/examples/approvals.json`, `approve_with_gap_acknowledgement_request`):

```json
{
  "creative_id": "4d2f8b6a-1c3e-4a75-9b08-5e7f1a3c9d02",
  "creative_version": 1,
  "manifest_sha256": "<manifest_sha256 from the manifest>",
  "channel_account_id": "6f1d2c3b-4a5e-4f60-8b71-92a3b4c5d6e7",
  "decision": "APPROVE",
  "gap_acknowledgements": [
    {
      "validation_run_id": "3c5e7a9b-4d6f-4b8a-9c2e-8a0b2c4e6a68",
      "gap_id": "LOW_OCR_CONFIDENCE:0",
      "note": "Read the image at full size: the two small words are 'research study' in the footer, as the image shows."
    }
  ],
  "expected_sequence": 0
}
```

Settings: `APPROVAL_VALIDITY_DAYS` (default 30) and `APPROVAL_REQUIRE_SEPARATION` (default true;
false only in local and demo, other environments refuse to start).

## Invalidation

Approvals are never updated. Staleness is computed on every read and recorded in
`approval_invalidations` (one row per approval and reason, so recording twice is harmless).

| Change | Reason | Recorded by |
|---|---|---|
| Edit (new version: text, caption, later channel/format/language) | `CONTENT_CHANGED` | the edit, in its own transaction |
| New image for the version | `ASSET_CHANGED` | reconcile, dispatch guard |
| Image list reordered, or an image added or removed (NRC-32; `details.approved_asset_ids`, `current_asset_ids`) | `ASSET_CHANGED` | reconcile, dispatch guard |
| New validation run for the version | `VALIDATION_CHANGED` | reconcile, dispatch guard |
| Image format approved without an image check (a Story approved before NRC-32; a client post whose approved report does not clear the gate, since its image is checked in that report) | `IMAGE_NOT_VALIDATED` | reconcile, dispatch guard |
| Policy activated or retracted | `POLICY_CHANGED` | reconcile, dispatch guard |
| New study snapshot | `STUDY_CHANGED` | reconcile, dispatch guard |
| Study closed, or its approved recruitment end date passed (`details.recruitment`: `closed`, `past`, `future`) | `STUDY_CLOSED` | reconcile, dispatch guard (its clock after the locks) |
| Media authorization expired | `MEDIA_AUTHORIZATION_EXPIRED` | reconcile, dispatch guard |
| Approval older than the validity period | `EXPIRED` | reconcile, dispatch guard |
| A later decision on the creative | `SUPERSEDED` | the next decision |

Reconcile: `uv run python -m scripts.reconcile_approvals [--tenant-id <id>]` as the database
owner, on a schedule. It checks approvals with no recorded invalidation and prints
`tenant=<id> invalidations=<n>`.

## Dispatch guard

`app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id, *, placement,
now=None)` is for NRC-14. Call it first in the dispatch transaction. It locks the creative row
(`FOR UPDATE`) and takes the study lock shared, rechecks freshness from the database and returns
a `DispatchClearance`: approval id, creative id and version, manifest hash, `asset_id`,
`asset_ids` (every approved media item in order: the image list for a carousel or multi-photo
post, one for an image post, none for text) and the
approved `placement`. Record the dispatch in the same transaction and commit; edits and study
closures wait until then.

- Freshness is judged at the time read from the guard's clock after the locks are held, so an
  approval or media authorization that expires while the dispatch waits for a lock is refused.
  `now`, if passed, is a lower bound (the later of the two is used).
- Stale: records the invalidations, commits them and raises `APPROVAL_NOT_FRESH`.
- `placement` (`app.services.approval_placement.DispatchPlacement`: channel, channel account,
  audience, site, destination URL) is where the dispatch will publish. It must match the
  approved placement field by field, nulls included. No account on either side:
  `APPROVAL_PLACEMENT_MISSING` (`details.missing_from`, `details.fields`). Any difference:
  `APPROVAL_PLACEMENT_MISMATCH` (`details.fields`). Nothing is recorded (the approval still
  covers its own placement); the caller rolls back.

Study lock: the API role can't take row locks on studies (no UPDATE right), so it is a
transaction advisory lock (`app.services.study_locks`). Anything that inserts a study snapshot
(closure, new facts) must call `lock_study_for_change(db, study_id)` first in its transaction.

## Waiting on other tickets

- NRC-8 (#36, merged on this demo branch only): image runs are stored by #36's worker with the
  checked asset id and S3 version id (`validation_runs.asset_id`, `asset_s3_version_id`), and
  `app.services.image_run_pins` reads them. A run stored with the simulated OCR or judge carries a
  coverage gap, so it blocks as `VALIDATION_INCOMPLETE`: the stored-validation requirement holds
  in simulator mode too. `tests/test_approval_image_runs.py` proves it with runs made by #36.
- #30 (Firoz): outbox events need a nullable `job_id`; approval and invalidation events come
  after it. Until then invalidation is synchronous on edit plus the reconcile script.
- NRC-13 / NRC-31 (done in NRC-49): `get_manifest` and `decide` accept only a channel account
  in the tenant, visible to the reviewer through NRC-31's groups, connected (`CONNECTED`, or
  `TEST_ONLY` while the Meta app is in development mode) and on the version's channel; anything
  else is 404, like another tenant's id.
- NRC-2 (#32, done in NRC-49): the manifest's audience, site and destination come from the
  version row. The study import (`scripts.import_study_snapshot`) takes `lock_study_for_change`
  before adding a snapshot to an existing study.
- Uploaded media (NRC-15): an upload attached to an Instagram version
  (`POST /creatives/{id}/media`) becomes the version's image as its Instagram copy, and
  `media_authorizations` carries the upload's release. Facebook versions can't attach uploads
  yet, so theirs stays empty.
- NRC-14 (done in NRC-49): scheduling, retry and the worker call the dispatch guard with the
  publication's placement (channel, account, the version's audience and site, and the link it
  posts: none yet). The worker role has SELECT on approvals, SELECT and INSERT on
  approval_invalidations and UPDATE on `creatives.updated_at` (for the row lock), migration
  `d8a41f6c2b37`. Placement refusals block the publication like `APPROVAL_NOT_FRESH`; nothing is
  sent. See docs/publications.md.
