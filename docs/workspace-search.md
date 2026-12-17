# Workspace list searches (web PR #17)

Numbered-page searches the web app calls for the drafts list and the review queue. The request
and response shapes are the web app's own (`src/api/workspace.ts` in nrc-marketing-web #17), so
its zod schemas parse our answers without a frontend change. Samples:
`contracts/examples/workspace_search.json`.

| Endpoint | Capability | Returns |
|---|---|---|
| `POST /creatives/search` | `creative:read` | `DraftPage` |
| `POST /approvals/search` | `creative:read` (as `GET /creatives/{id}/approvals`) | `ApprovalPage` |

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

## Client's own checked posts (NRC-40)

Both lists also hold validation-only creatives (`/client-creatives`), with
`creative_kind: client_creative` on each row (`creative` for generated ones). Open such a row
under `/client-creatives/{id}` and approve it with `GET /client-creatives/{id}/approval-manifest`
and `POST /approvals` with `creative_kind: client_creative` (docs/validation-only.md).

Its check is the version's newest valid validation report, as the approval gate reads it, and only
while it checked what the version holds (same content hash):

- `validation`: `RUNNING` while that report collects components; `NOT_RUN` without a report;
  `STALE` when only an older version has one, or the report is against another policy; else the
  report's outcome (`PASS` without `ready_for_approval` shows as `NEEDS_REVIEW`).
- Ready for review (`PENDING`): the report passed with `ready_for_approval`, against the active
  policy, and the study recruits on the version's snapshot.
- An approval is fresh as for a generated post, with the report in place of the runs: it must
  still be the version's report now.
- `prompt_preview` is the caption's first 80 characters and `q` searches the caption; in the
  queue `prompt` is `""` and `validation.run_id` is the report id. `is_own` covers who wrote a
  version up to this one or stored one of its uploads.

## Drafts: `POST /creatives/search`

Filters: `validation[]`, `review[]`, `study_id`, `created_by` (token subject), `updated_from`,
`updated_to`, `created_from`, `created_to`, `q` (the current prompt, the current caption, the study
title, the creator's subject or display name). Sort: `updated_at`, `created_at`, `prompt_preview`.
`counts`: drafts matching every filter except `validation`, per check result (results with no
draft are left out).

| `DraftSummary` field | From |
|---|---|
| `id`, `study_id`, `version` | the creative and its current version |
| `study_title` | the study's current title |
| `prompt_preview` | first 80 characters of the current version's prompt |
| `caption_preview` | first 80 characters of the current version's caption; `null` when it has none |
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
recruiting on the snapshot the version was written against. With an image list (NRC-32), every
listed image also needs a run that clears it now and whose newest one did not fail; runs of
images no longer listed don't count, and an approval of a list is fresh only while the list is
the same, in the same order.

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

## Review queue: `POST /approvals/search`

The backend has no "approval request" record and no submit step: NRC-12 stores decisions
(`approvals`, numbered per creative). A queue **entry is one creative version**:

- each decided version, with its latest decision; and
- the current version of each creative that is ready for review (above) and has no decision on
  that version yet: `PENDING`.

A decided version with no stored run at all (e.g. rejected before any check) is left out: the
web app's schema needs `validation.run_id` and an outcome, and we don't invent one.

Filters: `state[]`, `validation[]` (`PASS`, `FAIL`, `NEEDS_REVIEW`, `STALE`), `submitted_from`,
`submitted_to`, `exclude_own`, `due_before` (ISO date-time with offset), `decided_from`, `q` (the
creative id, caption, study title, the version author's subject or display name). Sort:
`submitted_at`, `due_at`, `creative_id`. `counts`: entries matching every filter except `state`,
per state.

| `ApprovalRequest` field | From |
|---|---|
| `approval_id` | the latest decision's id (use it with `POST /publications`); for `PENDING`, `"<creative_id>:v<version>"`, since no decision exists yet |
| `creative_id`, `creative_version` | the version in review |
| `study_title` | the study's current title |
| `caption`, `prompt` | that version; `caption` is `""` when it has none (the schema is a non-null string) |
| `channel_label` | the version's channel and format, e.g. `Facebook · Feed image` |
| `submitted_by` | who wrote that version (token subject) |
| `submitted_at` | when that version was saved |
| `due_at` | always `null`: no due dates in the backend |
| `state` | `PENDING`; else the decision: `REJECTED`, `CHANGES_REQUESTED`, `APPROVED` while fresh, `STALE` once not |
| `validation.outcome` | strictest outcome of the version's chosen runs (as for drafts) |
| `validation.is_current` | the version is the current one and every chosen run is against the active policy |
| `validation.run_id` | the version's chosen brief run (another kind's if it has no brief run) |
| `validation.open_findings` | number of findings in the chosen runs |
| `decided_by`, `decided_at`, `reason` | the latest decision on the version (`decided_by` is the reviewer's token subject); `null` for `PENDING` |
| `is_own` | the caller wrote any version up to this one or generated its image: the gate's authors, so approving would be 403 `SELF_APPROVAL_NOT_ALLOWED` |

`exclude_own` leaves out `is_own` entries. `due_before` matches nothing (no due dates); sorting
by `due_at` leaves the `approval_id` order.

## Studies: `POST /studies/search`

For the Studies page (web `StudySearchQuery` in `src/api/studies.ts`, proposed 8 Dec 2026 in the
web repo's `docs/contracts/workspace.md`). `GET /studies` stays for pickers. Any member who can
read creatives may call it, and it lists only the studies they are granted, like `GET /studies`.

| Field | Rule |
|---|---|
| `sort` | `title` or `approved_at` (the latest snapshot's). Ties by `study_id`. Studies with no approved snapshot sort last in both directions. |
| `availability` | Any of `recruiting`, `not_yet_recruiting`, `recruitment_ended`, `closed`, `no_approved_snapshot`. Read at the time of the request with the same rules as each item's `availability`, so a study can move from `not_yet_recruiting` to `recruiting` between two calls. |
| `approved_from`, `approved_to` | The latest snapshot's approval, as whole UTC days with both ends included. A study with no snapshot matches no range. |
| `q` | Words of the title or `external_ref`, any case, matched literally. |

The reply is `{items, total, page, page_size}` with no `counts`; each item is a `StudyRead` as
`GET /studies` gives it. Sample: `contracts/examples/studies_search.json`.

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
- `submitted_at` is the version's save time and `submitted_by` its author; there is no submit
  event to read.
- `PENDING` entries have no stored id; `approval_id` is the version key. `GET /approvals/{id}`
  and `POST /approvals/{id}/decision` (web proposals) don't exist: decisions go through
  `GET /creatives/{id}/approval-manifest` and `POST /approvals` (docs/approvals.md).

## Open questions for the frontend

1. Can `ApprovalRequest.validation` be nullable? Then decided versions with no stored run could
   be listed instead of left out.
2. `PENDING` ids are `"<creative_id>:v<version>"`. The review page should open by creative and
   version (`/marketing/approvals/post/:creativeId`), not by `approval_id`.
3. `decided_by`, `submitted_by` and `created_by` are token subjects. Show names from
   `GET /context` members, or should the API add `*_name` fields?
4. Dates are UTC days until the tenant has a time zone.
5. No due dates exist. Drop the "Past due" tile, or tell us where a due date would come from.
