# Workspace list searches (web PR #17)

Numbered-page searches the web app calls for the drafts list and the review queue. The request
and response shapes are the web app's own (`src/api/workspace.ts` in nrc-marketing-web #17), so
its zod schemas parse our answers without a frontend change. Samples:
`contracts/examples/workspace_search.json`.

| Endpoint | Capability | Returns |
|---|---|---|
| `POST /creatives/search` | `creative:read` | `DraftPage` |

## Common rules

- Same auth as every list: Bearer token, `X-Tenant-Id`, current membership. Rows come only from
  the caller's tenant (RLS plus an explicit `tenant_id` filter) and from studies the caller may
  use (`membership_studies`); anything else is simply not listed.
- **Read-only POST, no `Idempotency-Key`.** The search words can hold words of a prompt, and a
  GET would put them in the URL, proxy logs and access logs (OR-102). Nothing is written, so
  there is nothing to replay. The API enforces `Idempotency-Key` per route (the `IdempotencyKey`
  header dependency on each command); these routes don't declare it, and the tests check the
  published contract has no such header for them.
- Body: `sort` and `direction` (`asc`/`desc`) from a fixed list, `page` 1 to 1,000,000,
  `page_size` 10, 20, 30 or 50, optional `q` (at most 200 characters, NFC, blank = no search).
  Unknown fields, other sorts or sizes: 422 `VALIDATION_FAILED` with the field in
  `details.fields`. Arrays mean "any of these"; empty or left out means any.
- Dates are `YYYY-MM-DD` only, both ends included, `from` not after `to` (422 otherwise).
- `q` is a case-insensitive substring match (`ILIKE` with `%`, `_` and the escape character
  escaped, always a bound parameter), so `100%` finds "100%" and nothing else.
- Ties in the sort are broken by id (ascending), so a row never shows on two pages. A page past
  the end returns the last page; `page` says which one.
- Two statements per search after the active policy lookup: one aggregation for `counts` (whose
  sum over the shown groups is `total`) and one for the page. Statuses are computed set-based in
  SQL (`app/services/review_status.py`), no per-row queries. Existing indexes cover it
  (`ix_validation_runs_latest`, the approvals sequence key, `ix_jobs_tenant_id_state`); no
  migration.

## Drafts: `POST /creatives/search`

Filters: `validation[]`, `review[]`, `study_id`, `created_by` (token subject), `updated_from`,
`updated_to`, `created_from`, `created_to`, `q` (the current prompt, the study title, the
creator's subject or display name). Sort: `updated_at`, `created_at`, `prompt_preview`.
`counts`: drafts matching every filter except `validation`, per check result (results with no
draft are left out).

| `DraftSummary` field | From |
|---|---|
| `id`, `study_id`, `version` | the creative and its current version |
| `study_title` | the study's current title |
| `prompt_preview` | first 80 characters of the current version's prompt |
| `created_at`, `updated_at`, `created_by` | the creative row (`created_by` is the token subject) |
| `has_image` | the current version has a generated image (as `asset_id` on `GET /creatives/{id}`) |
| `validation` | below |
| `review` | below |

`validation` reads the current version's checks: per input kind the newest succeeded run with an
outcome, preferring one against the active policy (as the approval gate picks them).

| Value | When |
|---|---|
| `RUNNING` | a brief, caption or image validation job of the current version is queued or running |
| `NOT_RUN` | no run of any version |
| `STALE` | no run of the current version but one of an older version, or a chosen run is against another policy than the active one |
| `FAIL` / `NEEDS_REVIEW` / `PASS` | the strictest outcome of the chosen runs |

`review` reads NRC-12's decisions (`approvals`) and whether the current version waits for a
reviewer. There is no "submit" step in the backend: a version is **ready for review** when no
validation job of it is open, each required kind (brief; caption text when it has a caption;
image for `feed_image`) has a run against the active policy, none failed, and its study is
recruiting on the snapshot the version was written against.

| Value | When |
|---|---|
| `NOT_SUBMITTED` | no decision and the current version is not ready |
| `PENDING` | the current version is ready and has no decision yet |
| `APPROVED` | the latest decision approves the current version and is still fresh |
| `STALE` | the latest approval is no longer fresh, or a decision on an older version (other than changes requested) while the current one is not ready |
| `REJECTED` / `CHANGES_REQUESTED` | the latest decision on the current version; `CHANGES_REQUESTED` stays while the edited version is not ready |

An approval is fresh (`APPROVED`) when it is the creative's latest decision, of its current
version, not expired, has no recorded invalidation, was made under the active policy, the study
still recruits on the approved snapshot, and no image or succeeded run of the version is newer
than the approval. That is `stale_findings` in SQL.

## What is approximate

- **Ready for review** checks the run outcomes, not every gate rule. The approval manifest
  (`GET /creatives/{id}/approval-manifest`) stays the authority: a `PENDING` version can still
  have blockers there (an outdated image run, a coverage gap from a simulated model check, a
  mandatory rule unable to assess, media authorization). The reviewer sees them when opening it.
- Fresh vs stale uses "a newer image or run exists" for `ASSET_CHANGED` and
  `VALIDATION_CHANGED`, where the gate compares the exact runs and image; media authorization
  expiry isn't read (the list is always empty in v1). The reconcile job records the real
  invalidations, and the list reads them.
- Days are whole **UTC** days: the tenant has no time-zone setting yet.
