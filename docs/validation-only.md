# Validation-only creatives (NRC-40)

A client checks content they already have: pasted caption text and/or NRC-3 uploads. No
prompt, no generation job, no Higgsfield call, no social account and no publish permission.
Examples: `contracts/examples/nrc40.json`. All data there is synthetic.

## Setup

Nothing new to configure. Run `uv run alembic upgrade head` (revision `6c2f8e4a9d31`). The
regeneration estimate reuses `GENERATION_MAX_COST_USD_PER_IMAGE`.

## Flow

1. `POST /client-creatives`: `study_id` (one you are authorized for), `language`, `channel`,
   `post_format`, `caption` and/or `media_asset_ids` (READY uploads of the same study). Stores
   version 1 with `origin=CLIENT_UPLOAD`, `workflow_mode=VALIDATION_ONLY`.
2. `POST /client-creatives/{id}/validation-reports` with `{"version": n}`: one combined report.
3. If the report is `RUNNING`, `POST .../validation-reports/{report_id}/refresh` later.
4. Fix it in one of three ways:
   - `POST .../correction-proposals`, then `.../{proposal_id}/accept` or `/reject` (NRC-11).
   - `POST .../versions` with a new caption and/or new uploads (manual replacement).
   - `GET .../regeneration-estimate`, then `POST .../regeneration-requests` with
     `confirm: true` and the estimate shown (paid, explicit opt-in).
5. `GET .../versions/{n}` reads any version. The original stays as it was.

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
| caption | there is a caption | Wired: NRC-5 policy context + NRC-7 code checks of the rules it selects |
| image | an image is attached | NOT_AVAILABLE (NRC-8) |
| video | a video is attached | NOT_AVAILABLE (NRC-9). NRC-3 accepts MP4 since #54; a video is never read as an image |
| disclosures | always | Wired: disclosure rules over every text read |
| cross_media | caption + media, or 2+ media | NOT_AVAILABLE (needs NRC-8/9 text) |

- The caption goes through the same helpers as a caption validation job in main
  (`validations.gather_context`, `validations.graph_rules`, `rules.evaluate_graph_rules`), but
  inside the request. The model check of semantic rules runs only on the worker, so here a
  semantic rule with no prohibited phrase stays UNABLE_TO_ASSESS and the caption needs review.
  Without policy context the legacy bundle rules decide and the caption can't pass.
- Disclosure rules are the policy rules citing the snapshot clause `required_disclosures`
  (REC-07). Found in any text read: PASS. Not in the caption while an image is unread: it
  takes the image's status.
- A pending mandatory component: `state=RUNNING`, `outcome=null`.
- NOT_AVAILABLE, EXTRACTION_FAILED or RULES_MISSING: a blocker, and the outcome is at best
  NEEDS_REVIEW. FAIL from any component wins.
- No approved study snapshot: blocker `STUDY_CONTEXT_MISSING`, outcome NEEDS_REVIEW.
- Media with no storage version: blocker `STORAGE_VERSION_MISSING`, outcome at best
  NEEDS_REVIEW (see Pins).
- No active policy: `RULES_MISSING` on caption and disclosures.
- `ready_for_approval` is true only for PASS with no blockers. A report is never an approval:
  `approval_status` stays `NOT_REQUESTED`.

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

`usage_events` is insert-only, by category: `validation` (per component that ran),
`correction` (proposals, accepts) and `generation` (only after a confirmed opt-in). The
validation-only flow never writes `generation`.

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
`tenant_isolation`. Grants to `marketing_app` only, column-level for updates. Nothing for
`marketing_worker`. Rollback: `alembic downgrade c4e7a2b9d150` drops the seven tables.

## What is simulated

Only in tests, and labelled SIMULATED: image/video/cross-media validators, the NRC-11 engine
and the generation handoff. Production wiring uses the NotAvailable stand-ins.

## Waiting on others

| What | Owner | Blocker |
|---|---|---|
| Image OCR/visual component | Firoz | NRC-8, PR #36 not merged. Its jobs need a `creative_id`; an adapter must take an uploaded asset plus pins, or jobs must allow these creatives. |
| Text judge for captions | Dinesh / Firoz | NRC-7 (#31) judges captions in a worker job; these captions are checked in the request, so the model check needs a validation job for client content. |
| Video component | Firoz | NRC-9 not started. NRC-3 (#54) now stores READY MP4s with probe metadata; NRC-9 needs a transcript/scene validator behind the `video` port, and a video post format (`feed_image` is the only one). |
| Cross-media contradictions | Firoz | Needs NRC-8 OCR text and NRC-9 transcripts. |
| Correction proposals and overlay rendering | Firoz | NRC-11 not started. Port: `CorrectionEngine`. |
| Carousel | Firoz / Dinesh | No carousel post format in main (NRC-32). `feed_image` takes 1 item. |
| Approval invalidation | Dinesh | NRC-12 not in main. Plug `record_content_change` in as a `ContentChangeHook`. |
| Paid regeneration handoff | Dinesh | No path from a client creative to an NRC-6 generation job yet. |
| Export of corrected content and evidence | Firoz (ticket handoff; Jira lists NRC-30 under Praneeth) | NRC-30 (branch `feature/NRC-30-validation-report`) reads `validation_runs`, not these reports. |
| Client journey UI | Praneeth | NRC-41. |
