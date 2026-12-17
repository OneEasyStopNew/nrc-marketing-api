# Publications search (Publications page)

`POST /v1/marketing/publications/search` serves the web app's Publications page (web PR #17:
`PublicationQuery` in, `PublicationPage` out, as in `workspace.ts`). Samples:
`contracts/examples/publications_search.json`. Code: `app/services/publication_search.py`.

## Why a POST, and why no Idempotency-Key

The search words can hold words of a prompt; a GET would put them in the address, proxy logs and
access logs (OR-102). The call is read only: it runs three SELECTs and writes nothing, so it
does not declare the `Idempotency-Key` header and a repeat is harmless. In this API the key is
required per route (the `IdempotencyKey` dependency in `app/api/deps.py`), not by middleware, so
a read-only POST simply does not ask for it. No exemption mechanism is needed.

## Access

Same as `GET /publications`: `creative:read`, and only publications whose creative is in one of
your studies and whose account your access groups can see (`publications.visible_filters`, shared
by both). RLS binds the session to the tenant and the query also filters on it.

## Request

| Field | Rule |
|---|---|
| `sort` | `publish_at`, `created_at` or `creative_id` (required). Ties broken by publication id. |
| `direction` | `asc` or `desc` (required) |
| `page` | 1 to 100000; past the end the last page comes back (`page` in the answer says which) |
| `page_size` | 10, 20, 30 or 50 |
| `view` | `upcoming`, `attention`, `history`; left out: every view |
| `state` | UI states (any of). `PARTIAL`/`MANUAL` are accepted and match nothing |
| `channel` | the UI's 8 networks (any of). Only `facebook`/`instagram` accounts exist |
| `publish_from`, `publish_to` | `YYYY-MM-DD` of the wall time, both included, from <= to |
| `q` | up to 200 characters; case-insensitive, `%` and `_` taken literally. Matches the publication id, the creative id, the caption, the study title or the account name |

Unknown fields, other values, or a date in any other form: 422.

## Mapping (backend publication to UI row)

A backend publication goes to one account, so `channels` always has one entry.

| UI field | From |
|---|---|
| `publication_id`, `creative_id`, `creative_version`, `created_by`, `created_at` | the publication |
| `study_title` | the creative's study (current title) |
| `caption` | the published version's caption; `""` when it has none |
| `publish_at` | `scheduled_local_time` as `YYYY-MM-DDTHH:MM:SS`; null for publish-now |
| `timezone` | `timezone`; `"UTC"` for publish-now (it has no zone; the UI shows no time for it) |
| `state` | see below |
| `state_reason` | `state_message`, else `state_code`, else a fixed sentence for VALIDATING/SUBMITTING |
| `channels[0].account_id/channel/account_name` | the channel account |
| `channels[0].format` | from `content_type`: text "Text post", image "Feed image", video "Feed video", short_video "Reel" |
| `channels[0].state` | same as `state` |
| `channels[0].permalink` | `permalink_url` (set only once confirmed; simulated posts have an `.invalid` link) |
| `channels[0].error` | `state_reason` when FAILED, BLOCKED or UNKNOWN; else null |

| Backend state | UI state | View |
|---|---|---|
| QUEUED, SCHEDULED | same | upcoming |
| VALIDATING, SUBMITTING, PROCESSING | PROCESSING ("sending") | upcoming |
| FAILED, BLOCKED, UNKNOWN | same | attention |
| PUBLISHED, CANCELLED | same | history |

`PARTIAL` and `MANUAL` are never sent: a publication has one account and every account publishes
through the API. Each publication is in exactly one view, so the counts add up to the total.

## Counts, calendar and sort

- `counts`: per view, every filter except `view`. `total`: matches including `view`.
- `by_day`: per day of `publish_at`, every filter except `view` (as the fake server). Publish-now
  posts have no wall time, so they have no day and drop out when `publish_from`/`publish_to` is
  given.
- `publish_at` sorts by the moment the post goes out: the wall time resolved in its own zone, or
  for publish-now the moment it was queued (`created_at`). Rows in different zones therefore sort
  in real order, not by the wall-clock digits.

Three queries per call (counts, days, page), each joining account, version and study in SQL.

## Open points

- Publish-now posts: `timezone` is `"UTC"` and they are not on the calendar. If the UI wants them
  on the day they were sent, we need a tenant time zone (none exists yet).
- `study_title` is the study's current title, not the snapshot title the version pinned.
- Format names are this service's own; they match the UI's examples ("Feed image", "Reel") but no
  backend list of format names exists yet.
