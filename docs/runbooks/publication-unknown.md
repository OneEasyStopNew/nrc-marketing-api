# Publication UNKNOWN: reconcile without posting twice (NRC-14, Instagram NRC-15, NRC-32 formats)

UNKNOWN means the request may have reached Meta but no reliable answer came back (timeout,
dropped connection, 5xx, an unreadable body, or a worker that stopped mid-call). The post may be
live. The system never sends it again on its own, and retry is refused until it is settled.

Alert `PublicationOutcomeUnknown` (`deploy/monitoring/alerts.yaml`) fires on the worker lines
below; work through the sections in order for each publication it names.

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

## Instagram

Every Instagram attempt records its container (`provider_container_id`) before anything can be
published, and `publish_requested_at` right before `media_publish`. So `RECONCILE_NEEDS_REVIEW`
does not happen for Instagram: the worker asks the container.

- Container `PUBLISHED`: PUBLISHED. If the media id never came back there is no permalink; a
  person may add it with `confirmed_published` and the IG media id (from the post's
  `instagram.com/p/...` page via Meta Business Suite, or `GET /{ig-user-id}/media`); the worker
  checks the id belongs to the account and stores Instagram's permalink.
- Container `ERROR` or `EXPIRED`: FAILED, nothing was published; retry makes a new container.
- Container `FINISHED` after `PUBLICATION_PROCESSING_TIMEOUT_SECONDS`: the publish answer was lost
  and Instagram shows no publication. Check the profile grid and Reels tab around
  `publish_requested_at`. Found: `confirmed_published` with the media id. Not there:
  `confirmed_not_published`, then retry (a new attempt and container; the old one is never
  published again and expires after 24 hours).
- Carousels (NRC-32) are the same, by the carousel container; look for one post with all items.

## Facebook multi-photo posts and Page Stories (NRC-32)

- Multi-photo post: the photos are uploaded unpublished first (`provider_child_ids`), but those
  ids do not lead to the post, so a lost `/feed` answer is section 3: look for one post with all
  the photos around `publish_requested_at`. Unused unpublished photos are deleted by Meta after
  24 hours and are never visible.
- Page Story: the photo or video id (`provider_media_id`) is recorded before the publish call,
  and the worker looks for it in the Page's Story list (`GET /{page}/stories`). Not found by the
  timeout: check the Page's Stories (archived Stories count) and use section 3.

## 4. Many at once

Pause first (`POST /publishing-controls/pause`, or `PUBLISHING_PAUSED=true` for all tenants),
then check Meta's status page and the worker's error logs. A wave of
`CONFIRMATION_UNAVAILABLE` usually means a token or permission problem: run
`POST /channel-accounts/{id}/check` and reconnect the account, then `lookup` again.
