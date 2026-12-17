# Meta policy alerts and the review reminder (NRC-70)

Builds on the ad spend sync (`docs/meta-ads-spend.md`) and the bound ad account (`docs/meta-ads-accounts.md`).
When Meta disapproves an ad of a bound ad account, the hourly sync opens an in-app alert with
Meta's reasons. The same screen shows a weekly reminder to review Meta's ad rules. Samples:
`contracts/examples/policy_alerts.json`.

## What an alert is

- One alert per ad (`META_AD_DISAPPROVED`). It holds the ad's name, Meta's reasons as Meta words
  them, `opened_at` and `last_seen_at`.
- It opens when the sync sees the ad with `effective_status` DISAPPROVED.
- It resolves (`resolved_at` set) when a later sync sees the ad `ACTIVE` on Meta. While the ad is
  in review, paused or in any other state, the alert stays open. A resolved alert stays listed
  until someone dismisses it.
- It reopens if Meta disapproves the ad again. An alert that was resolved and then reopens is
  undismissed, so people see it again. It keeps its `opened_at` and its place in the list.
- It stays on the social set of the first sync that saw the ad, even when another social set bound
  to the same ad account syncs the ad later.
- If writing alerts fails, the spend sync still succeeds and the failure is logged.
- A dismissal hides the alert for everyone in the tenant (`dismissed_at`, `dismissed_by` = the
  login's token subject). Dismissing it again changes nothing.
- Only ads in a bound ad account that the sync can read produce alerts. Nothing else is checked.
- When Meta gives a reason for one platform only, it is shown as `<platform>: <key>: <reason>`.

## Who sees it

Capability `policy_alert:manage`, held by roles `policy_admin` and `admin`. Other roles get 403 on
all three routes.

## Routes (all under `/v1/marketing`, with `X-Tenant-Id`)

| Method and path | What |
|---|---|
| `GET /policy-alerts?limit&cursor&include_dismissed` | Alerts newest opened first. Dismissed alerts are hidden unless `include_dismissed=true`. `limit` 1 to 100, default 50. Response: `items`, `next_cursor`, `review_links`, `reminder`. 404 when the cursor names no alert of the tenant. |
| `POST /policy-alerts/{alert_id}/dismiss` | Hides the alert for the tenant. Returns the alert. 404 for an unknown alert or another tenant's. |
| `POST /policy-review-reminder/dismiss` | Records that this login reviewed the rules now. Returns the reminder state. Other logins are not affected. |

## The reminder

- Per login. `reminder.due` is true when this login never dismissed it, or the interval has
  passed since its last dismissal. `next_due_at` is when it is due again.
- The interval is `POLICY_REVIEW_REMINDER_INTERVAL_DAYS` (default 7).
- `META_POLICY_REVIEW_LINKS` sets the `review_links` shown with it (label and URL; a URL listed
  twice is refused at startup, and 1 to 10 https links are required). Unset, it lists Meta's
  advertising standards and community standards pages.

## Settings

| Name | Meaning |
|---|---|
| `AD_SPEND_SYNC_ENABLED` | Must be `true`, or no alert is ever opened. The alerts come from the sync. |
| `META_POLICY_REVIEW_LINKS` | Review links shown with the reminder. |
| `POLICY_REVIEW_REMINDER_INTERVAL_DAYS` | Days until the reminder is due again for a login. |

## What it does NOT do

- It does not detect changes to Meta's policy text. The reminder only asks people to look.
- It does not cover organic post rejections, only ads in a bound ad account the sync can read.
- It does not notify anyone by Slack. What is emailed is in the next section.
- It does not change or appeal anything on Meta.

## Alert emails (NRC-100)

The ad spend sync emails the tenant's alert recipients about three things:

- An ad Meta newly disapproved, or disapproved again after it was accepted.
- A campaign over its budget.
- A campaign spending ahead of its budget. Each campaign gets at most one of these emails in 24 hours.

Rules:

- One email per sync and social set. It lists up to 20 ads and up to 20 campaigns, and counts the
  rest. The Ads page has them all.
- Two social sets on one ad account can each email about the same campaign. A rejected ad is
  emailed once: the first claim sets `email_queued_at`, so the other set leaves it out.
- Before sending, the worker reads the rows again. An ad Meta accepts again, an alert
  dismissed in the app, or a campaign back on track is left out. If nothing is left, no email is sent.
- Recipients are the tenant's `alert_recipients`. Manage them with `scripts/alert_recipients.py`
  (commands: list, add, remove, test). There are at most 50. All go in Bcc.

Settings:

| Name | Meaning |
|---|---|
| `ALERT_EMAIL_MODE` | `off` (default) closes the events unsent. `live` sends through SES. |
| `ALERT_EMAIL_FROM_ADDRESS` | The sender, a verified SES identity. Required in live mode. |
| `ALERT_EMAIL_TIMEOUT_SECONDS` | Time for one SES call (default 10, at most 60). Below `WORKER_LEASE_SECONDS` in live mode. |
| `ALERT_EMAIL_MAX_CONCURRENT_EVENTS` | Alert emails the connector workers send at once (default 1). |

Live mode also needs `WEB_APP_URL`, since the emails link to it. Start-up refuses live mode
without them.

Queueing:

- What is still to be emailed is stored on the alert (`email_queued_at` empty) and on the campaign
  (`pacing_email_owed`), together with the state that caused it. If queueing the email fails, the
  sync still succeeds and the next one queues it, as long as the ad is still rejected or the
  campaign still over or ahead of its budget.

Retries:

- Throttling, an SES 5xx, a call with no answer, and a credential that is not ready yet are tried
  again up to `WORKER_EVENT_MAX_ATTEMPTS`, after 1, 5, 25 and then 60 minutes, so the default five
  tries cover about an hour and a half. A call with no answer may still have been
  sent, so an email can arrive twice. That is on purpose: a paid generation or a post is never
  repeated blindly (NRC-29), because it would charge or post twice, but a repeated alert email does
  neither, and one that is never sent can leave a rejected ad unnoticed.
- A refusal (unverified sender, access denied, rejected message, suspended account) ends it at once.
- After the last try the email is not sent. The log says so, and the alert stays in the app.

With `ALERT_EMAIL_MODE=off`, events are closed unsent. Switching to live later sends no backlog of
old alerts.

Not emailed: billing alerts, and changes to the policy rules.

What AWS needs:

- A verified sender identity in SES, in the worker's region.
- SES production access. In the sandbox every recipient must be verified too: one that is not makes
  SES refuse the whole email, for everyone on the list.
- `ses:SendEmail` on the connector worker's role. The API needs nothing.

## Rollback

The migration's downgrade drops the alert and reminder tables. That forgets every alert and every
dismissal and reminder. Roll back only if you accept that (see `docs/migrations.md`).

## API changes (for the frontend)

- New routes: `GET /v1/marketing/policy-alerts`, `POST /v1/marketing/policy-alerts/{alert_id}/dismiss`,
  `POST /v1/marketing/policy-review-reminder/dismiss`.
- `GET /policy-alerts` query parameters: `limit` (1 to 100, default 50), `cursor` (UUID from
  `next_cursor`), `include_dismissed` (default false).
- Response `PolicyAlertList`: `items` (`PolicyAlertRead`), `next_cursor`, `review_links`
  (`label`, `url`), `reminder` (`due`, `last_dismissed_at`, `next_due_at`).
- `PolicyAlertRead`: `id`, `social_set_id`, `ad_account_id`, `kind`, `meta_ad_id`, `ad_name`,
  `reasons` (list of strings), `opened_at`, `last_seen_at`, `resolved_at`, `dismissed_at`,
  `dismissed_by`.
- `PolicyReminderRead` (also the response of the reminder dismiss): `due`, `last_dismissed_at`,
  `next_due_at`.
- Statuses: 200 on all three; 403 `FORBIDDEN` without `policy_alert:manage`; 404 `NOT_FOUND` on an
  unknown alert or another tenant's, and on a cursor that names no alert.
- New capability `policy_alert:manage`. The web should use it, not `membership:manage`, to show the
  alerts and the reminder on Home. Both roles that hold it are `policy_admin` and `admin`.
- New response enum value `kind: META_AD_DISAPPROVED`. Release order: the web build that reads these
  routes must ship with or after this API. Its strict zod enums reject an unknown value, so an
  older web build fails on the list. Records with this kind already exist once a sync has run, so
  this is not only for new alerts.

Dismiss, list and reminder are tenant-scoped. Nothing in these routes takes an `Idempotency-Key`
or `If-Match`.
