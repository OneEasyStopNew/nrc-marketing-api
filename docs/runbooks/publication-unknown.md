# Publication UNKNOWN: reconcile without posting twice (NRC-14)

UNKNOWN means the request may have reached Meta but no reliable answer came back (timeout,
dropped connection, 5xx, an unreadable body, or a worker that stopped mid-call). The post may be
live. The system never sends it again on its own, and retry is refused until it is settled.

Ids only in tickets and chat: tenant, publication, attempt, post and trace ids. Never paste
tokens, signed media URLs or post text.

## 1. Find them

`GET /v1/marketing/publications?state=UNKNOWN`. On each: `state_code`
(`PROVIDER_OUTCOME_UNKNOWN`, `SUBMIT_INTERRUPTED`, `PROCESSING_TIMEOUT`,
`CONFIRMATION_UNAVAILABLE`), `unknown_since`, and on the current attempt `provider_post_id`,
`provider_media_id`, `provider_trace_id`. Worker logs: `metric=publication.outcome_unknown` and
`publication needs operator review`, with the same ids and `correlation_id`.

## 2. If an id is recorded

The worker already looks it up every `PUBLICATION_POLL_SECONDS` until
`PUBLICATION_PROCESSING_TIMEOUT_SECONDS`. After that, or after reconnecting a token, ask again:

```
POST /v1/marketing/publications/{id}/reconcile   {"resolution": "lookup"}
```

Published -> PUBLISHED with Meta's permalink. A reel whose upload never completed -> FAILED
(`PROVIDER_UPLOAD_INCOMPLETE`; nothing was published). Still in progress -> stays UNKNOWN.

## 3. If no id is recorded (`RECONCILE_NEEDS_REVIEW`)

Open the Page (as a Page admin) and look for the post around `submitted_at` with the approved
caption.

- Found it: copy the post id (`<page id>_<post id>`, from the post's URL or Meta Business Suite)
  and send
  `{"resolution": "confirmed_published", "provider_post_id": "...", "note": "what you checked"}`.
  The worker verifies the id with Meta before showing PUBLISHED.
- Not there after a few minutes (Meta can be slow to show posts): send
  `{"resolution": "confirmed_not_published", "note": "what you checked"}`. The publication becomes
  FAILED (`OUTCOME_CONFIRMED_NOT_PUBLISHED`) and can be retried with `POST .../retry`.

The person and note are kept on the attempt (`resolved_by`, `resolution_note`).

## 4. Many at once

Pause first (`POST /publishing-controls/pause`, or `PUBLISHING_PAUSED=true` for all tenants),
then check Meta's status page and the worker's error logs. A wave of
`CONFIRMATION_UNAVAILABLE` usually means a token or permission problem: run
`POST /channel-accounts/{id}/check` and reconnect the account, then `lookup` again.
