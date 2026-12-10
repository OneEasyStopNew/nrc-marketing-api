# Connecting Threads and publishing to it (NRC-34)

Threads profiles are rows in `channel_accounts` (channel `threads`), so the shared account list,
disconnect, social sets, access groups, limits and the publish gate (NRC-13, NRC-31) work for them
unchanged. This ticket adds the Threads login, the token lifecycle, the capability record and a
publish client the NRC-14 scheduler calls. It does not schedule anything itself.

Checked against **Threads API v1.0** on 1 Dec 2026:
[posts](https://developers.facebook.com/documentation/threads/posts),
[overview / media specs and limits](https://developers.facebook.com/documentation/threads/overview),
[troubleshooting / container status](https://developers.facebook.com/documentation/threads/troubleshooting),
[publishing reference](https://developers.facebook.com/documentation/threads/reference/publishing),
[access tokens](https://developers.facebook.com/documentation/threads/get-started/get-access-tokens-and-permissions),
[long-lived tokens](https://developers.facebook.com/documentation/threads/get-started/long-lived-tokens),
[debug token](https://developers.facebook.com/documentation/threads/reference/debug),
[changelog](https://developers.facebook.com/documentation/threads/changelog).

## Setup (owner: whoever holds the Meta developer app)

- A Meta app with the "Access the Threads API" use case. It has its own **Threads app id and
  secret** (App Dashboard > Use cases > Threads > Settings), separate from `META_APP_ID`.
- Redirect callback URL: `https://<api host>/webhooks/threads/oauth/callback`, per environment.
- Permissions: `threads_basic` (always) and `threads_content_publish`. Nothing else is requested.
- Until App Review gives Advanced Access to `threads_content_publish`, only people added as
  **Threads Testers** (App roles) can connect and be published to: keep `THREADS_APP_MODE=development`.
- Settings: `THREADS_APP_ID`, `THREADS_APP_SECRET` (Secrets Manager), `THREADS_OAUTH_REDIRECT_URI`,
  `THREADS_APP_MODE`, plus the shared `WEB_APP_URL` and `TOKEN_ENCRYPTION_KEY`. Without them the
  Threads endpoints answer 501. See `.env.example`.

## Flow

1. Admin (`membership:manage`) calls `POST /integrations/threads/connect` and sends the browser to
   `authorization_url` (`https://threads.com/oauth/authorize`).
2. Threads returns to `GET /webhooks/threads/oauth/callback`. The OAuth `state` is
   `<tenant>.<secret>`, single use, 10 minutes; only its SHA-256 is stored. A replayed, forged or
   other-tenant state lands on `?threads_connect=failed&reason=invalid_state` and Threads is not
   called.
3. The API swaps the code (1 hour, single use) for a short-lived token (1 hour), then a long-lived
   one (60 days), reads the profile (`/me`) and the granted scopes (`/debug_token` with the app
   token), keeps the token encrypted on the session and redirects with
   `threads_connect=confirm_account`.
4. The same admin reads `GET /integrations/threads/connections/{id}` (other admins and tenants get
   404) and confirms with `POST .../confirm {"threads_user_id": ...}`. Only the profile the login
   returned can be bound, and only once. The tenant's connected-account limit is checked here
   (`SOCIAL_LIMIT_REACHED`). The token moves to the account, encrypted with
   `channel-account:<tenant>:<account>`; the session's copy is wiped.
5. New accounts appear outside any social set; an admin adds them to a set (NRC-31).

Reconnect: `POST /integrations/threads/accounts/{id}/reconnect`, same browser flow; it refreshes
the account only if the same Threads profile logs in (otherwise `reason=account_mismatch`).
Disconnect: the shared `POST /channel-accounts/{id}/disconnect` (state DISCONNECTED, token
deleted, posts already live stay live). The Meta check/reconnect endpoints refuse Threads
accounts with 409 `ACCOUNT_CHANNEL_MISMATCH`.

## States

| State | Can publish | When |
|---|---|---|
| TEST_ONLY | Threads testers only | `THREADS_APP_MODE=development` |
| PENDING_APP_REVIEW | no | `in_review` |
| CONNECTED | yes | `live` (Advanced Access granted) |
| PERMISSION_MISSING | no | `threads_content_publish` declined |
| EXPIRED / REVOKED | no | Threads no longer accepts the token (check, or a refused send) |
| DISCONNECTED | no | disconnected in Marketing |

`POST /integrations/threads/accounts/{id}/check` asks Threads now (debug_token) and refreshes the
token (`th_refresh_token`) when 30 days or less are left. `expires_at` is the earlier of the token
expiry and the 90-day permission grant (a refresh extends the grant only for public profiles).

## Capabilities

The record is `app/services/channel_capabilities/threads.py` (version
`threads-v1.0-2026-12-01-nrc34`, stored on the account at connect and refresh). Enabled: text,
image, carousel (`multi_image`, 2-20 images/videos, one post), video, link. Not enabled: short
video (no separate Threads type), story (unsupported). Limits: text 500 characters (emoji count as
UTF-8 bytes), 5 distinct links, images JPEG/PNG up to 8 MB and 10:1, video MP4/MOV up to 1 GB and
300 s, 250 API posts per rolling 24 h, no native scheduling.

## Publishing (for NRC-14)

Order per send: `dispatch_gate.check_dispatch(...)` (NRC-31) ->
`threads_accounts.load_publish_target(db, tenant_id, account_id, config, api)` (re-checks state,
scope and token expiry, refreshes a due token, 409 `ACCOUNT_NOT_PUBLISHABLE` otherwise) ->
`ThreadsPublisher(api).advance(target, post, progress)`, repeated.

`ThreadsPost` is the exact approved content (text, media with a stable `media_ref` and a public
URL such as a presigned link, `link_attachment`, `topic_tag`, `made_with_ai` for Threads' AI label,
`reply_control`). Its `fingerprint()` excludes only the media URLs. `check_post()` lists what
breaks Threads' limits; text is never shortened.

Store `step.progress.model_dump(mode="json")` after every call: each call makes at most one Threads
write (quota check, one container per call, wait until FINISHED, publish, permalink).

| outcome | scheduler does |
|---|---|
| CONTINUE | call again now |
| WAIT | call again after `retry_after` (30 s, then 60 s polls, 5 min cap) |
| RETRY_LATER | nothing went live; call after `retry_after` (throttling 15 min, quota 1 h, backoff with jitter, 5 tries) |
| MEDIA_EXPIRED | sign fresh links for the same media and call again (bounded) |
| UNKNOWN | the post may be live: call again later to reconcile; never start a new publication; `needs_operator` if it cannot be confirmed |
| PUBLISHED | `progress.media_id`, `permalink`, `published_at`; calling again sends nothing |
| FAILED | `error_code`; `reconnect_required` -> `threads_accounts.mark_access_lost(...)` |

No double posting: a container is published only after Threads reports it FINISHED, and
`publish_requested` is stored before the publish call, so a lost answer or a worker that dies
inside it comes back to a status check, not a second publish. A container already PUBLISHED is
matched to the post by type and exact text in the account's recent posts.

## What is simulated

All tests use `tests/fake_threads.py`, a fake Threads API behind `httpx.MockTransport`. No test
reaches Threads. Ids, tokens, profiles and URLs are synthetic.

## Uninstall and data deletion callbacks (App Review)

Enter in the App Dashboard (Use cases > Access the Threads API > Settings), with the same
`<api base>` as in [meta-accounts.md](meta-accounts.md#deauthorize-and-data-deletion-callbacks-app-review):

| Dashboard field | URL |
|---|---|
| Uninstall (deauthorize) callback URL | `<api base>/webhooks/threads/uninstall` |
| Delete (data deletion) callback URL | `<api base>/webhooks/threads/data-deletion` |

Same format, checks, logging and answers as the Meta callbacks, signed with
`THREADS_APP_SECRET` (a request signed with the Meta secret is refused). The user id is the
Threads user, which is the connected Threads account itself (`provider_account_id`), so older
accounts are found too.

- **Uninstall:** that Threads account becomes `DISCONNECTED` in every tenant with its token
  wiped (actor `threads:uninstall`), and their unfinished logins are closed. Publishing to it is
  blocked by the dispatch gate.
- **Data deletion:** the same (actor `threads:data-deletion`), then the person's Threads id,
  username and name are replaced on the account (`deleted-<random>`, "Deleted Threads profile")
  and in its history rows, and cleared from login sessions. Publications and approvals that name
  the account stay; their `permalink_url` (a public post link) is kept as part of the record.
  The answer and status URL work as for Meta, under `/webhooks/threads/data-deletion/{code}`.

Meta's Threads docs name the two dashboard fields but not the payload; this assumes the
Facebook Login `signed_request` format, signed with the Threads app secret. Check it once with a
Threads tester removing the app.

## Pending

- **Live evidence (provider access):** a Meta app with the Threads use case, Threads Testers and a
  designated test profile; Advanced Access for `threads_content_publish` via App Review for
  public use. Owner of the Meta developer app. Until then nothing here has run against Threads.
- **Assumptions to confirm live:** Threads refuses publishing a container twice; the
  `threads_publishing_limit` shape; recent-post matching for reconcile.
- **Scheduler and publication records (NRC-14):** route Threads publications to the publisher,
  persist `progress`, time zones/DST, cancellation, periodic token refresh for idle accounts
  (call the check), and multichannel partial success. The worker role needs SELECT/UPDATE on
  `channel_accounts` for `load_publish_target` (not granted here).
- **Creatives for Threads (NRC-8/9/12):** no creative post format or approval targets Threads
  yet; video assets need the media pipeline (NRC-3 accepts images only).
- **Insights and delete:** need `threads_manage_insights` / `threads_delete` and App Review; not
  requested.
- **Uninstall and data deletion callbacks:** built (see above); the URLs go in the app's
  Threads settings; they are under `/webhooks`, which API Gateway already routes without Cognito.
- **Frontend (NRC-39, Praneeth):** connect/confirm screens, states and capabilities.

## Rollback

`alembic downgrade` to `cffa90ce0c04` drops `threads_connect_sessions` (unfinished logins). Threads
rows stay in `channel_accounts`; code without NRC-34 cannot read the `threads` channel value, so
disconnect and archive them before rolling the code back.
