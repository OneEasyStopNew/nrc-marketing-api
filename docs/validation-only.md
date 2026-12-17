# Validation-only creatives (NRC-40)

A client checks content they already have: pasted caption text and/or NRC-3 uploads. No
prompt, no generation job and no Higgsfield call. Once the report passes, the post can be
approved (NRC-12) and published (NRC-14) like a generated one: see "Approve and publish".
Examples: `contracts/examples/nrc40.json`. All data there is synthetic.

## Setup

Run `uv run alembic upgrade head` (revisions `6c2f8e4a9d31`, `8d3a5c1e7f20`, `f3c7a1d9e5b2`
and `c9e4b7a1d3f6`). The caption's model check uses NRC-7's `VALIDATION_MODEL_MODE` and the worker's
judge settings as they are (see `.env.example`). The image check uses NRC-8's settings as they are: `IMAGE_VALIDATION_MODE` (`off`, `simulator` outside
production, `live`) and the worker's OCR, judge and storage settings (see `nrc8.md`). The
regeneration estimate reuses `GENERATION_MAX_COST_USD_PER_IMAGE`.

## Flow

1. `POST /client-creatives`: `study_id` (one you are authorized for), `language`, `channel`,
   `post_format`, `caption` and/or `media_asset_ids` (READY uploads of the same study). Stores
   version 1 with `origin=CLIENT_UPLOAD`, `workflow_mode=VALIDATION_ONLY`. A version with a
   video takes its post format from the video's shape (`post_formats.video_post_format`, from the
   upload's stored width and height): 9:16 is `short_video` (a Reel), any other shape keeps
   `feed_image` until the feed video formats exist. The response shows the stored format. Only
   a new version (create, or a manual replacement with new `media_asset_ids`) picks a format;
   a stored version never changes. An approval needs the video of a `short_video` version
   (`VIDEO_MISSING`); the publish path takes it as the Reel content type.
2. `POST /client-creatives/{id}/validation-reports` with `{"version": n}`: one combined report.
3. If the report is `RUNNING`, `POST .../validation-reports/{report_id}/refresh` later.
4. Fix it in one of three ways:
   - `POST .../correction-proposals`, then `.../{proposal_id}/accept` or `/reject` (NRC-11).
   - `POST .../versions` with a new caption and/or new uploads (manual replacement).
   - `GET .../regeneration-estimate`, then `POST .../regeneration-requests` with
     `confirm: true` and the estimate shown (paid, explicit opt-in).
5. `GET .../versions/{n}` reads any version. The original stays as it was.
6. Approve and publish (below) once the current version's report passes.

Every command takes `Idempotency-Key`. Commands that make a version need
`If-Match: "<current version>"`: a stale one answers 412 with `details.current_version`.

A retry with the same key and body gets the response that was committed the first time (same
status, body and `ETag`, header `Idempotent-Replayed: true`), never the current state. An edit
that made v2 whose response was lost still answers v2 after someone made v3, and makes
nothing. This holds for create, report, proposals, accept, reject, manual replacement and the
regeneration opt-in (even if the estimate or handoff changed since). The same key with another
body answers 409 `IDEMPOTENCY_KEY_REUSED`.

## The combined report

| Component | Mandatory when | Today |
|---|---|---|
| caption | there is a caption | Wired: one NRC-7 caption validation job per version (NRC-5 policy context, code checks, model check of the semantic rules); its stored run is the result (see Caption) |
| image | an image is attached | Wired: one NRC-8 image validation job per image (see Images). NOT_AVAILABLE while `IMAGE_VALIDATION_MODE=off` |
| video | a video is attached | Wired: one NRC-9 video validation job per video, the same as an image (see Images). NOT_AVAILABLE while `VIDEO_VALIDATION_MODE=off`; a video is never read as an image |
| disclosures | always | Wired: FACT-02 from the caption check (captions only); the legacy REC-07 also counts media |
| cross_media | caption + media, or 2+ media | Wired: one cross-media validation job per version once every text is read, the caption, each image's OCR text and each video's on-screen text and speech judged together; its stored run is the result (see Cross-media) |

- The caption is checked on the worker and its stored run decides it (see Caption). Without
  policy context the legacy bundle rules decide and the caption can't pass.
- The disclosure rule is FACT-02, the study's required wording, or REC-07, its legacy id in the
  demo seed (FACT-02 is preferred; no rule: `RULES_MISSING`). Product decision by Firoz
  (FACT-02 stays captions only, as the active bundle says): the disclosures box shows exactly
  the caption check's FACT-02 result. It waits (`PENDING`) while the caption check runs, is
  `UNABLE_TO_ASSESS` when the caption check completed without judging FACT-02, and takes the
  caption's status when the caption could not be checked. Wording found only in an image, an
  image run's judgement or a video's text is added to the component `detail` as information
  ("The wording is in the image, but the rule checks captions only.") and never changes the
  result: a caption FAIL stays FAIL. Text read with low confidence or by the simulated OCR is
  mentioned the same way, as "read with low confidence". Unread, pending or doubtful media
  never blocks or changes it, and our code adds no on-screen disclosure requirement for a
  video: a video run's own FACT-02 result stays in the video component.
- The legacy REC-07 keeps the NRC-40 decision (Prabhu, 10 Dec,
  [NRC-40](https://24hlogistics.atlassian.net/browse/NRC-40)): the caption or an image can
  pass it. For an image its NRC-8 rule results count, not its text. Not in the caption while an
  image is unread: it takes the image's status. Text read with low confidence or by the
  simulated OCR never passes it: needs review. Only content where neither has it is flagged
  (disclosures FAIL). It goes once rules carry a check name.
- A disclosure found for the content covers the caption's and each image's own disclosure
  result, only for the rules the decision covers: REC-07 (`CAPTION_OR_IMAGE_RULES`; policy rules
  have no placement field) and only while the bundle checks it on both `text` and `image`. Their
  FAIL (or review) becomes PASS with a reason naming the decision; the original result, reason
  and findings move to the component's (and media check's) `overrides`, and their outcome
  follows the other rules. An outcome held for another reason (a media hold, unsure OCR, missing
  context) stays. Any other disclosure rule, or REC-07 checked on the image only, keeps each
  component's own result: an image that lacks it still fails.
- A pending mandatory component: `state=RUNNING`, `outcome=null`.
- NOT_AVAILABLE, EXTRACTION_FAILED or RULES_MISSING: a blocker, and the outcome is at best
  NEEDS_REVIEW. FAIL from any component wins.
- No approved study snapshot: blocker `STUDY_CONTEXT_MISSING`, outcome NEEDS_REVIEW.
- Media with no storage version: blocker `STORAGE_VERSION_MISSING`, outcome at best
  NEEDS_REVIEW (see Pins).
- No active policy: `RULES_MISSING` on caption and disclosures.
- `ready_for_approval` is true only for PASS with no blockers. A report is never an approval:
  `approval_status` stays `NOT_REQUESTED`; the approval state is in
  `GET /client-creatives/{id}/approvals` (`effective`).

## Caption (NRC-7)

Every caption goes through the same caption validation job (`text_validation`, outbox event
`validation.run`) a generated creative's caption gets, owned by the validation-only version
(`client_creative_id`, `client_creative_version`). The worker gathers the policy context, runs
the code checks, asks the judge about the semantic rules they left open, and stores a
`validation_runs` row (input kind `text`). So each version has a stored caption run, the same
run a generated caption has. The request only queues; it never calls the model.

1. `POST .../validation-reports`: the caption is `PENDING`, `components[caption].job_id` names
   the job, `waits_on` is "NRC-7 caption validation job (worker)" and the report is `RUNNING`.
2. The worker runs the job. `POST .../refresh` then reads it: the stored run becomes the caption
   result (`validation_run_id`, outcome, rule results, findings, coverage gaps).

- Queued also when the code checks FAIL the caption (the run stores the FAIL) and with
  `VALIDATION_MODEL_MODE=off` (the semantic rules stay UNABLE_TO_ASSESS and the run needs
  review). With the model on, the worker asks it about the open rules as it does for a generated
  caption, under the worker's budget checks.
- Reuse: a finished run with an equal NRC-7 reuse key (same caption, target, policy version,
  study snapshot, judge setup and day) is copied to this version at once (`source_run_id`), with
  no job. A job still running for this creative with an equal key is joined.
- Limits: NRC-7's per-tenant active validation limit applies. At the limit the caption stays
  `PENDING` with no job and a later refresh tries again. `POST /validations` answers 429 there
  and the worker runs every job it is given, so the report never queues past the limit.
- No job without an approved study snapshot (a job pins the snapshot): the phrase checks run in
  the request and the caption can't pass (`STUDY_CONTEXT_MISSING`). No active policy or no
  caption rule: `RULES_MISSING`, no job.
- A job that stops without a run (failed, cancelled, gone): the request runs the code checks and
  holds their result at NEEDS_REVIEW at best, with a coverage gap saying the job did not finish.
  Never a pass.
- `GET /validations/{id}` and `GET /jobs/{id}` serve generated creatives only, so they answer 404
  for these jobs and runs.

## Images (NRC-8)

Each image of the version gets the same image validation job a generated creative's image gets
(`image_validation_jobs`): the worker reads exactly the pinned storage version, checks its
sha256, reads the text with OCR, runs the text rules and both judges, and stores a
`validation_runs` row pinned to the asset, storage version and checksum. The job and the run
belong to the validation-only version (`client_creative_id`, `client_creative_version`); nothing
is generated and no social account is used.

1. `POST .../validation-reports`: the image is `PENDING`, `media_checks[i].job_id` names the job
   and the report is `RUNNING`.
2. The worker runs the job. `POST .../refresh` then reads it: `media_checks[i]` gets
   `validation_run_id`, outcome, rule results, findings and coverage gaps.

- OCR text evidence: a finding's `offending_excerpt` with `image_region` and `region_source`
  `ocr` (or `model_estimate` for a vision finding), and the `ocr_engine_version`. The run also
  keeps the text the rules read (`validation_runs.result.ocr`: text, low-confidence word count,
  simulated or not) for the cross-media check. The API never returns it and it is never logged.
  A run whose text could not be read keeps none.
- Reuse: a finished run with an equal NRC-8 reuse key (same bytes and storage version, upload
  authorization state, policy version, study snapshot, target, checking setup and day) is
  copied to this version at once (`source_run_id`), with no job and no second charge. A new
  policy version is another key, so the image is checked again. An edit that keeps the image
  joins the check still running for an earlier version; its run is copied once stored.
- Never PASS without a read: text that could not be read stores a run that needs review; bytes
  that no longer match the pin, an unreadable file or a missing object fail the job, and the
  image is `EXTRACTION_FAILED`. An image without a storage version is `NOT_AVAILABLE` (the
  worker can't pin it). No approved snapshot or no image rules: `NOT_AVAILABLE` or
  `RULES_MISSING`.
- A disclosure missing from the image fails REC-07 in the image's stored NRC-8 run, the same as
  for a generated image; in the report it is covered when the caption has it (see above).
- Limits: NRC-8's per-tenant active and daily image limits apply. At the limit the image stays
  `PENDING` (no job) and a later refresh tries again.
- Several images (once a carousel format exists): each is checked on its own and listed in
  `media_checks`; any FAIL fails the component, otherwise an unread image decides its status,
  otherwise the strictest outcome wins. Component `rule_results` are the worst per rule.
- Tenant isolation: jobs and runs carry the tenant and RLS applies. `GET /validations/{id}` and
  `GET /jobs/{id}` serve generated creatives only, so they answer 404 for these runs.

## Cross-media

Each text is checked on its own by its component. `cross_media` reads the caption and the text
each image's NRC-8 run and each video's NRC-9 run (on-screen text and speech, without time
labels) kept together, and reports what no text shows alone. Like the caption it goes through
the worker: a cross-media validation job (`cross_media_validation`, outbox event
`validation.run`) owned by the validation-only version, and its stored run is the result. The
request never calls the model, so the model-judged rules (CHV-01, FED-02 to FED-09) now run.

1. `POST .../validation-reports` (or a refresh) with every text read: `cross_media` is `PENDING`,
   `components[cross_media].job_id` names the job, `waits_on` is "NRC-7 cross-media validation
   job (worker)" and the report is `RUNNING`.
2. The worker reads the texts again from the version's stored rows (the caption, and each
   image's and video's run for exactly the pinned asset, checksum and storage version), never
   from the request. It gathers the policy context for the texts together (as for the caption),
   runs the code checks across them, asks the judge about the semantic rules they left open when
   `VALIDATION_MODEL_MODE` is on, and stores a text run under the job's id.
3. `POST .../refresh` reads it: `validation_run_id`, outcome, rule results, findings and
   coverage gaps. The run is kept only if its input hash (the labelled texts) matches the texts
   read now.

What the checks find:

- a prohibited phrase or a study fact split across two texts, e.g. "FREE" ending the image and
  "Treatment and parking are covered" starting the caption (REC-05). Both orders are read,
  joined by a space. The finding has the excerpt and says which texts; no span or region.
- age ranges that differ between texts (caption "aged 30 to 75", image "ages 18-75"): REC-08
  FAIL, even when each range alone is inside the approved one (a review on its own).
- the model's answer for the other semantic rules (CHV-01, FED-02 to FED-09), over the texts
  under their labels. The judge is told it reads the texts of one post, not one caption. A
  model finding has no span (its offsets would be into a statement the reader never sees).

A rule that only requires wording, and every disclosure rule (REC-07, FACT-02), are left out: the
disclosures component judges them (FACT-02 on the caption alone, REC-07 on the caption or an
image). With `VALIDATION_MODEL_MODE=off` the semantic rules stay UNABLE_TO_ASSESS and the run
needs review. Without policy context the legacy checks run and it can't pass.

- Reuse: a finished run with an equal key (same labelled texts and sources, target, policy
  version, study snapshot, judge setup and day) is copied to this version at once
  (`source_run_id`), with no job. A job still running for this creative with an equal key is
  joined. The key and the job's target are `cross_media_reuse_key` and `cross_media_target` in
  `app/services/validation_only/cross_media_keys.py`.
- Limits: the same as the caption's (`job_admission.admit`): the per-tenant active validation
  limit and the early daily budget check. At either the component stays `PENDING` with no job
  and a later refresh tries again. The worker's per-check cap, spend ledger, retries and
  deadline are the caption job's (`ValidationJobHandler`).
- A job that stops without a run (failed, cancelled, gone) or whose run was made from other
  texts than the ones read now: the request runs the code checks and holds their result at
  NEEDS_REVIEW at best, with a coverage gap saying the job did not finish. Never a pass. A FAIL
  from the code checks stays a FAIL.
- `GET /validations/{id}` and `GET /jobs/{id}` serve generated creatives only, so they answer 404
  for these jobs and runs. The cross-media run has no IRB flag and is not in the approval
  manifest's `validation_run_ids`.

What stays in the request, with no job and no model call:

- No active policy: `RULES_MISSING`. No approved snapshot: `NOT_AVAILABLE`.
- Fewer than two texts with words (an image with no text): PASS, with a detail saying so.
- A media item still being checked: `PENDING` (`waits_on` the NRC-8 or NRC-9 job), so the
  report waits. Nothing is queued until every text is read.
- Text not read (OCR failed, a run stored before the text was kept, image or video validation
  off): that status (`EXTRACTION_FAILED`, `NOT_AVAILABLE`). Never a pass, unless a FAIL was
  already found in the texts that were read.
- Text read with low confidence, by a simulated reader, or from a video not read in full (frames
  left out, speech not transcribed): the code checks run in the request and it is at best
  NEEDS_REVIEW, with a gap. No job: it could not pass anyway.

For the legacy REC-07 the disclosures component reads a video's text as one more text when the
video was read in full and with confidence; otherwise the video run's own disclosure results
count, as an image's do. For FACT-02 a video's text is information only (see the disclosures
box above): a FACT-02 FAIL on the video run does not fail the box.
The NRC-40 decision that a disclosure in the caption covers the media's own result is for image
posts only: a video keeps its own disclosure result.

Usage: one `validation` event with provider `nrc7-cross-media-job` when the job's run is first
read; the request's own code checks (`nrc7-rules-across+nrc5-context`) are recorded only when
they run in the request.

## Approve and publish

Same endpoints and rules as a generated creative (`approvals.md`, `publications.md`), with
`creative_kind: client_creative`:

1. `GET /client-creatives/{id}/approval-manifest?channel_account_id=<Page>`. The manifest is
   `approval-manifest-client-v1`: caption, first media item as `asset`, its upload's person
   flag, and `validation_report` (the newest valid report whose hash and pins match the
   version). There is no prompt and no per-run list to adjudicate.
2. `POST /approvals` with `creative_kind: client_creative` and the manifest hash. The creator
   cannot approve their own post. One approval per creative, as for generated posts: approving
   another Page supersedes the last one until NRC-68.
3. `POST /publications` with `creative_kind: client_creative`, the approval and its hash. The
   worker re-checks the approval, the report and the media before the Meta call.

Blockers: no report or one still running `VALIDATION_MISSING`; FAIL `VALIDATION_FAILED`;
NEEDS_REVIEW `VALIDATION_UNRESOLVED` (no adjudication for reports yet); other not-ready
`VALIDATION_INCOMPLETE`; another policy version `VALIDATION_STALE`; an image post without an
image `IMAGE_MISSING`. The disclosure rule is part of the report, so it holds
here too. A new version (manual replacement or accepted correction) records `CONTENT_CHANGED`
on every approval of an older one; publish then answers 409 `PUBLICATION_NOT_ALLOWED`
(`APPROVAL_NOT_FRESH`). `GET /client-creatives/{id}/approvals` lists decisions and the
effective state.

Instagram: client uploads are not converted, so an Instagram publication answers
`MEDIA_NOT_INSTAGRAM_READY`. Facebook Pages work.

## States

- Report `state` is execution (RUNNING, SUCCEEDED). `outcome` is the content result.
- Creative `content_status`: NOT_VALIDATED, CHECKING, BLOCKED, READY_FOR_APPROVAL. It reads the
  newest valid report of the current version, and only if that report's pins match it.
- Proposal `status`: PROPOSED, ACCEPTED, REJECTED, SUPERSEDED (a newer version was made).

## Versions and invalidation

- Versions and their media rows are insert-only for the app role. `content_sha256` covers the
  caption, each media pin in order and the target. The report records it.
- A new version (accept or manual replacement) marks older reports invalidated
  (`CONTENT_CHANGED`), supersedes open proposals of older versions, and calls the change hooks.
  The new version is validated in the same transaction.
- A picture repair (`image_repair`, `video_repair`), or an overlay NRC-11 cannot render,
  answers 409 `AUTOMATED_EDIT_UNSUPPORTED` with `details.options`. Nothing changes.

## Pins

A media item is pinned by asset (upload) id, storage version (`s3_version_id`, shown as
`storage_version_id`) and checksum, copied from the immutable asset row. The pin is stored on
the version's media rows, in the report (`media`), on a media correction proposal (`media`)
and in the regeneration handoff. Identical bytes in another upload or another object version
are different content: another hash, never matched.

- A refresh runs only while the version holds exactly the report's pins; otherwise 409
  `REPORT_INPUTS_CHANGED` and nothing changes. Proposals and `content_status` use only a
  report whose pins match.
- Accepting an overlay/subtitle correction needs the item at that position to have exactly the
  proposal's pin, else 409 `CORRECTION_NOT_APPLICABLE`.
- No storage version (bucket without versioning; NRC-3 accepts these with a warning): pinned
  as null. Null matches only null for the same asset and checksum, never a present version.
  The bytes under the key could change, so the report gets `STORAGE_VERSION_MISSING` and is
  never ready for approval.

## Usage

`usage_events` is insert-only, by category: `validation` (per component that ran; the caption's
stored job run as `nrc7-caption-job`, the cross-media run as `nrc7-cross-media-job`, and the code checks as `nrc7-rules+nrc5-context` only
when they run in the request: no approved snapshot, or a job that stopped; the image
component as `nrc8-image`, on the report and on each refresh that read its jobs), `correction`
(proposals, accepts) and `generation` (only after a confirmed opt-in). The validation-only flow
never writes `generation`. The image jobs' OCR and judge calls are bounded by NRC-8's limits.

## Spend caps

These cover the live policy checks (NRC-7 text, NRC-8 image), not the checks above. Figures
are from Prabhu's cost check on 10 Dec.

| Setting | Default | What happens |
|---|---|---|
| `VALIDATION_MAX_COST_USD_PER_CHECK` | 0.05 | Before every model call and Textract read the worker works out the worst case. Above the cap, or a model with no price, or the job's calls together past the cap (retries and the fallback included), the call isn't made and the run needs review (`VALIDATION_COST_LIMIT`). |
| `VALIDATION_DAILY_BUDGET_USD_PER_TENANT` | 15 | At admission: spend in the last 24 hours (the generation ceiling's window) plus $0.05 for each queued, running or new job; past it, 429 `VALIDATION_DAILY_BUDGET_REACHED`, retryable. In the worker: every paid call is reserved first, and one that would pass the budget isn't made; the run needs review (`VALIDATION_DAILY_BUDGET_REACHED`). |
| `VIDEO_VALIDATION_MAX_COST_USD_PER_MINUTE` | 0.50 | Validated only, until video validation (#57) is merged. |

The worst case is the prompt bytes divided by 3 as input tokens, plus image tokens, plus the full
`VALIDATION_MODEL_MAX_OUTPUT_TOKENS`, at the price in
`app/services/providers/validation_cost.py`. The Sonnet fallback is checked at its own price.

Every paid call is a `validation_spend` row (`app/services/validation_spend.py`). Before the call
the worker inserts it as `reserved` at the worst case, in its own transaction, holding a
per-tenant advisory lock while it sums the tenant's last 24 hours and the job's earlier calls, so
two jobs can't both take the last of the budget. After the call it is `settled` at the billed
cost (from the reported usage, or the worst case if usage is missing or the call failed in a way
that may be billed), or `released` to zero when the provider refused it before any billable work
(throttled, rejected, retired model). A worker that dies mid-call leaves the row `reserved`, still
counting its worst case. RLS ENABLE + FORCE; `marketing_worker` inserts and may update only the
settlement columns, `marketing_app` reads. Simulated runs are never capped and record nothing.

Example: a caption with 5 rules and 15 evidence passages is about 13 KB of prompt. On Mistral
Large 3 the worst case is about $0.005; on Sonnet 4.6 about $0.048, just under the cap. Billed
cost is usually far lower, since the reply rarely uses all 2,000 output tokens.

### Near-limit staging run

Production keeps `VALIDATION_MODEL_MODE` and `IMAGE_VALIDATION_MODE` at `off` until this run
passes on staging (Vishnu, 11 Dec). It proves the worker's per-call reservation, not just the 429
at admission: the connector worker gets a tiny budget while the API keeps $15, so checks are
admitted and the worker has to stop them itself. Staging must be running this change. Each check
costs real Bedrock money, well under a cent on Mistral.

1. Note the test tenant's spend in the last 24 hours (owner role, staging DB):

   ```sql
   SELECT coalesce(sum(cost_usd_micros), 0) / 1e6 AS usd FROM validation_spend
   WHERE tenant_id = '<tenant-id>' AND created_at > now() - interval '24 hours';
   ```

2. Give the worker a budget about $0.03 above that (here the spend was $0, so 0.03). An env var
   on the container wins over the chart's ConfigMap:

   ```powershell
   kubectl -n nrc-marketing set env deployment/connector-worker VALIDATION_DAILY_BUDGET_USD_PER_TENANT=0.03
   kubectl -n nrc-marketing rollout status deployment/connector-worker
   ```

3. Queue checks until the worker refuses. A fresh creative each time, since an unchanged one is
   reused rather than checked again. `$token` is a creator's Cognito id token for the tenant:

   ```powershell
   $api = "https://<staging-api-host>/v1/marketing"
   $h = @{ Authorization = "Bearer $token"; "X-Tenant-Id" = "<tenant-id>" }
   $runs = foreach ($n in 1..12) {
     $c = Invoke-RestMethod -Method Post "$api/creatives" -ContentType application/json `
       -Headers ($h + @{ "Idempotency-Key" = [guid]::NewGuid() }) `
       -Body (@{ study_id = "<study-id>"; language = "en"; channel = "facebook"; post_format = "feed_image"
                 prompt = "Near-limit run $n`: invite adults with high blood pressure to our study." } | ConvertTo-Json)
     (Invoke-RestMethod -Method Post "$api/validations" -ContentType application/json `
       -Headers ($h + @{ "Idempotency-Key" = [guid]::NewGuid() }) `
       -Body (@{ creative_id = $c.id; creative_version = $c.version; input_kind = "brief" } | ConvertTo-Json)).validation_run_id
   }
   # A few minutes later: the reasons of every run that couldn't use the model.
   $runs | ForEach-Object { (Invoke-RestMethod "$api/validations/$_" -Headers $h).rule_results } |
     Where-Object result -eq "UNABLE_TO_ASSESS" | Group-Object reason | Select-Object Count, Name
   ```

   Pass: the first runs use the model, the rest end `NEEDS_REVIEW` with
   `VALIDATION_DAILY_BUDGET_REACHED` in the reason, and the worker log has
   `validation call refused (budget)` lines.

4. Capture the totals:

   ```sql
   SELECT state, count(*) AS calls, sum(cost_usd_micros) / 1e6 AS usd,
          sum(estimate_usd_micros) / 1e6 AS reserved_usd
   FROM validation_spend
   WHERE tenant_id = '<tenant-id>' AND created_at > now() - interval '24 hours'
   GROUP BY state;
   ```

   Pass: no `reserved` rows left once the runs finish, and the `usd` total is at or under the
   step 2 budget.

5. Optional: the same budget on the API answers the next `POST /validations` with 429
   `VALIDATION_DAILY_BUDGET_REACHED` (`kubectl ... set env deployment/marketing-api ...`).

6. Put staging back, then check the variable is gone:

   ```powershell
   kubectl -n nrc-marketing set env deployment/connector-worker deployment/marketing-api VALIDATION_DAILY_BUDGET_USD_PER_TENANT-
   kubectl -n nrc-marketing rollout status deployment/connector-worker
   kubectl -n nrc-marketing exec deploy/connector-worker -- printenv VALIDATION_DAILY_BUDGET_USD_PER_TENANT
   ```

   It should print 15 (from the ConfigMap). Paste the outputs of steps 3 and 4 in the PR, then
   turn production to `live` in `values-production.yaml`.

## Database

Tables: `client_creatives`, `client_creative_versions`, `client_creative_media`,
`validation_reports`, `correction_proposals`, `usage_events`, `client_creative_replays` (the
committed response per idempotency key, insert-only). All have RLS ENABLE + FORCE and
`tenant_isolation`. Grants to `marketing_app`, column-level for updates; `marketing_worker`
reads `client_creative_versions` only (the image job's target). Rollback: `alembic downgrade
c4e7a2b9d150` drops the seven tables.

`8d3a5c1e7f20` lets `jobs` and `validation_runs` belong to a validation-only version:
`client_creative_id` and `client_creative_version` (foreign keys to `client_creatives` and
`client_creative_versions`), `creative_id`/`creative_version` nullable, and a CHECK
(`one_creative`): exactly one owner, and a validation-only owner only for an image job or run.
Rolling it back deletes those image jobs (pending ones too), their outbox events and their
runs. First, every report that names one of them in `components[].media_checks[]` (a finished
run or a job still running) is invalidated (`invalidated_at`, an `invalidation_reason` starting
"Image checks removed by a rollback") and those ids are cleared from it, so no report points
at a deleted row. Its media pins stay: after upgrading again, request a new report for the
version. Reports that used no image check are left as they were.

`f3c7a1d9e5b2` widens the `one_creative` CHECKs so a validation-only owner may also have a
caption validation job (`text_validation`) and run (input kind `text`). Rolling it back first
invalidates every report naming one of them (`components[].job_id` or `validation_run_id`, an
`invalidation_reason` starting "Caption checks removed by a rollback") and clears those ids,
then deletes those jobs, their outbox events and their runs, and restores the image-only CHECKs.

`e5b8d2c4a917` widens them again for video checks (`video_validation` jobs, input kind `video`
runs). Its rollback does not delete anything: while any validation-only video job or run exists
it refuses before changing anything, because their spend, operator actions and outbox events are
the audit trail and upgrading again could not bring them back. Archive them under a reviewed plan
first. With none, it only restores the narrower CHECKs.

`a4c8e2b6d913` widens the `jobs` CHECK once more for cross-media checks (`cross_media_validation`
jobs; their run is an ordinary `text` run, so `validation_runs` is untouched). Its rollback also
refuses, before changing anything, while any validation-only cross-media job exists, for the same
reason, and otherwise only restores the narrower CHECK.

`c9e4b7a1d3f6` lets `approvals` and `publications` belong to a validation-only version (same
columns, foreign keys and `one_creative` CHECK as `jobs`), allows a `publication` carrier job
for one, and grants the worker SELECT on `client_creatives` (and UPDATE of `updated_at`, for
the dispatch lock), `client_creative_media` and `validation_reports`. Rolling it back deletes
validation-only publications (items, attempts, carrier jobs, outbox events) and approvals
(with their invalidations), then restores the NOT NULL creative columns.

## What is simulated

Only in tests, and labelled SIMULATED: the NRC-11 engine and the generation handoff.
Production wiring uses the NotAvailable stand-ins. The image, video and cross-media components
are real; their tests script only OCR, the transcriber, the judges and storage
(`tests/test_validation_only_images.py`, `tests/test_validation_only_videos.py`).

## Waiting on others

| What | Owner | Blocker |
|---|---|---|
| Correction proposals and overlay rendering | Firoz | NRC-11 not started. Port: `CorrectionEngine`. |
| Feed video formats | Firoz / Dinesh | A video that is not 9:16 (1:1, 4:5, 16:9) has no video post format yet and stays `feed_image`. When they land, change `video_post_format` in `app/services/validation_only/post_formats.py`. |
| Carousel | Firoz / Dinesh | No carousel post format in main (NRC-32). `feed_image` takes 1 item. The image component already checks each image and reports per image. |
| Several accounts in one approval | Dinesh | NRC-68 (branch `feature/NRC-68-multi-account`) not in this branch; client approvals follow it once merged. |
| Instagram for client uploads | Product (Prabhu) | Publishing needs a converted JPEG; converting means the bytes posted differ from the bytes validated. |
| Approving a NEEDS_REVIEW report | Product (Prabhu) | Reports have no per-finding adjudication yet, so NEEDS_REVIEW blocks approval. |
| Paid regeneration handoff | Dinesh | No path from a client creative to an NRC-6 generation job yet. |
| Export of corrected content and evidence | Firoz (ticket handoff; Jira lists NRC-30 under Praneeth) | NRC-30 (branch `feature/NRC-30-validation-report`) reads `validation_runs`, not these reports. |
| Client journey UI | Praneeth | NRC-41. |
