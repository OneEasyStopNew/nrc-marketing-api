# Connecting YouTube channels and uploading videos and Shorts (NRC-37)

Builds on NRC-13 (connected accounts, `docs/meta-accounts.md`) and NRC-31 (social sets, access
groups, capability registry, publish gate, `docs/social-accounts.md`). A connected channel is a
row in `channel_accounts` with `channel = youtube`, so sets, groups, limits and history work as
for any other account.

Checked on 1 Dec 2026 against YouTube Data API v3 and Google OAuth 2.0:
[videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert),
[resumable uploads](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol),
[videos](https://developers.google.com/youtube/v3/docs/videos),
[channels](https://developers.google.com/youtube/v3/docs/channels),
[quota costs](https://developers.google.com/youtube/v3/determine_quota_cost),
[revision history](https://developers.google.com/youtube/v3/revision_history),
[OAuth web server flow](https://developers.google.com/identity/protocols/oauth2/web-server),
[PKCE](https://developers.google.com/identity/protocols/oauth2/native-app),
[refresh token expiry](https://developers.google.com/identity/protocols/oauth2),
[Shorts rules](https://support.google.com/youtube/answer/15424877),
[upload size and length](https://support.google.com/youtube/answer/71673).
The verified values live in `app/services/channel_capabilities/youtube.py`
(`youtube-v3-2026-12-01-nrc37`).

## Connect flow

1. A tenant admin clicks Connect YouTube. The web app calls
   `POST /v1/marketing/integrations/youtube/connect` and sends the browser to
   `authorization_url` (Google's consent screen).
2. The URL asks for exactly `youtube.upload` and `youtube.readonly`, with `access_type=offline`
   and `prompt=consent` (so Google returns a refresh token every time) and PKCE S256. The OAuth
   `state` is `<tenant>.<secret>`, single use, 10 minutes; only the secret's SHA-256 is stored.
   The PKCE verifier is stored encrypted and never leaves the API.
3. Google sends the browser to `GET /webhooks/youtube/oauth/callback`. The API exchanges the code
   (with the verifier), reads the channel (`channels.list mine=true`, 1 quota unit), stores the
   refresh token encrypted on the sign-in, and redirects to
   `<WEB_APP_URL><return_path>?youtube_connection=<id>&youtube_connect=select_channel`. Failures
   land with `youtube_connect=failed`; `error_code` on the connection says why
   (`login_cancelled`, `state_expired`, `google_error`, `no_refresh_token`, `no_channel`,
   `account_not_offered`, `account_limit_reached`, `account_in_use_elsewhere`).
4. The same admin reads `GET .../connections/{id}` and picks the channel:
   `POST .../connections/{id}/channel {"channel_id": "UC..."}`. Nobody else can read or finish
   that sign-in (404). The bind refreshes the token and re-reads the channel; it checks the
   tenant's account limit (NRC-31) before creating the row.
5. The refresh token moves to the account, encrypted with `TokenCipher` and the context
   `channel-account:<tenant>:<account>`; the sign-in's copy is deleted.

A Google sign-in reaches one channel: the brand account or personal channel the person picks on
Google's account chooser. To connect another channel, sign in again and pick it there.

A YouTube channel can be connected (not DISCONNECTED) in one tenant only: a partial unique index
refuses a second tenant with `409 ACCOUNT_IN_USE_ELSEWHERE`, without saying which tenant.

Check: `POST /integrations/youtube/channels/{id}/check`. Reconnect:
`POST /integrations/youtube/channels/{id}/reconnect` (same browser flow; must reach the same
channel, else `account_not_offered`). List, capabilities and disconnect use the shared
`/channel-accounts` endpoints. Disconnect revokes the Google grant (best effort; the token is
deleted here either way). The Meta check and reconnect endpoints answer
`409 ACCOUNT_CHANNEL_MISMATCH` for a YouTube channel, so a Google token never reaches Meta.

## Account states

| State | Can publish | Meaning |
|---|---|---|
| TEST_ONLY | yes, private | `YOUTUBE_APP_MODE=testing`: consent screen in Testing, only its test users can connect, Google ends the refresh token after 7 days (`expires_at`) |
| CONNECTED | yes, private only until audited | `unaudited`: consent screen verified, API compliance audit not passed (`state_reason` says so) |
| CONNECTED | yes | `audited` |
| PERMISSION_MISSING | no | a scope was unticked on Google's screen, or the channel is not linked |
| EXPIRED / REVOKED | no | Google refused the refresh token (7-day Testing limit / access removed) |
| DISCONNECTED | no | disconnected in Marketing |

Private-only is this app's rule, not YouTube's: on 2 Nov 2026 YouTube stopped forcing private for
unverified projects. Until the audit passes, `load_publish_target` allows `private` only and the
upload client refuses `unlisted`/`public` (`PRIVACY_NOT_ALLOWED`).

## Uploading (for NRC-14)

No scheduler here. NRC-14 drives `app/services/youtube_publishing.py`, the same pattern as
NRC-34's Threads publisher:

1. At scheduling: `dispatch_gate.evaluate(...)` with content type `video` or `short_video`.
2. Right before each send: `dispatch_gate.check_dispatch(...)`, then
   `youtube_accounts.load_publish_target(db, tenant, account, config, api)` on a worker session
   bound to the tenant. It refuses another tenant's account (404), a non-publishable state, a
   missing scope, or a refresh token Google refuses (marks the account REVOKED/EXPIRED, 409
   `ACCOUNT_NOT_PUBLISHABLE`). Reuse the target until `access_expires_at`.
3. `YouTubePublisher.advance(target, video, progress, source)` makes at most one YouTube write
   per call; store `progress.model_dump(mode="json")` after every call and act on `outcome`:
   `CONTINUE` (call again), `WAIT` (YouTube processing; after `retry_after`), `RETRY_LATER`
   (quota, throttling, outage; nothing new created), `MEDIA_UNAVAILABLE` (give a fresh source for
   the same media), `UNKNOWN` (the video may exist; reconcile, never start a new upload),
   `COMPLETED`, `REJECTED` (a video exists but YouTube rejected it or processing failed), `FAILED`
   (nothing created).
4. `YouTubeVideo` is the approved upload: title, description, tags, category, language, privacy,
   made-for-kids, synthetic-media disclosure, paid placement and the media (ref, SHA-256, size,
   type, duration, display size). Privacy and the three declarations have no defaults and are
   always sent; `fingerprint()` binds them, and a progress refuses another fingerprint.
   `check_video()` lists what blocks an upload; run it after any channel adaptation.
5. `VideoSource.read(offset, length)` returns the approved bytes (e.g. ranged reads of the
   versioned S3 object); the client sends 8 MiB chunks (`YOUTUBE_UPLOAD_CHUNK_BYTES`).

`progress.status` is what the UI shows: NOT_SENT, UPLOADING, UPLOADED (video id stored, not yet
confirmed), PROCESSING, PRIVATE / UNLISTED / PUBLIC (as `videos.list` reports, which can differ
from what was asked), REJECTED, FAILED, UNKNOWN. Only PUBLIC is a public post.

Recovery: the resumable session URI is stored encrypted in the progress. A lost chunk answer asks
YouTube what it stored (`bytes */total`) and continues in the same session. A new session is
started only while the last chunk has never been sent (`final_chunk_requested` is stored first),
because only the last byte creates a video. A lost last answer is UNKNOWN and reconciled through
the same session; if that session has expired, it stays UNKNOWN with `needs_operator`. Transient
failures and session restarts are bounded (5 and 2).

Shorts: a Short is an ordinary `videos.insert` upload; YouTube classifies square or vertical
videos up to 3 minutes as Shorts. `format=short` is refused if the approved media is longer or
wider than tall; after processing, `short_eligible` reports what YouTube measured (rotation
included). Eligibility is not a promise of Shorts placement.

Videos over 15 minutes need a phone-verified channel: the client reads `longUploadsStatus` first
and refuses with `long_upload_not_allowed` otherwise.

## Quota

`videos.insert` has its own bucket since 1 Jun 2026: 1 unit per call, 100 calls a day by default
for the whole Google project (every tenant together). `videos.list` and `channels.list` cost 1
unit each from 10,000 a day. `quotaExceeded`/`uploadLimitExceeded` give `RETRY_LATER` with
`quota_exhausted` (one hour), never a new upload. Polling slows to every 10 minutes after 30
minutes of processing and gives up as UNKNOWN after 24 hours.

## Setup

Settings (`.env.example`): `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` (Secrets
Manager), `YOUTUBE_OAUTH_REDIRECT_URI` (this API's `/webhooks/youtube/oauth/callback`, exactly as
registered), `YOUTUBE_APP_MODE`, plus the shared `WEB_APP_URL` and `TOKEN_ENCRYPTION_KEY`.
Without them, connecting answers 501 and listing still works.

## What is simulated

All tests use `tests/fake_youtube.py`, a simulated Google OAuth server and YouTube Data API
behind `httpx.MockTransport`. No test reaches Google. Nothing in the app is simulated.

## Pending

- Google Cloud project, OAuth client (web application) with the staging and production redirect
  URIs, consent screen verification (sensitive scopes) and the YouTube API compliance audit and
  quota extension: the team (not done; until then use `YOUTUBE_APP_MODE=testing` with listed test
  users). Then a real private upload to a designated test channel for the staging evidence.
- The scheduler, publication records, retries across restarts, approval invalidation and partial
  multichannel handling: NRC-14 (the client returns everything it needs).
- Validated video media (duration, size, hash, a readable source): Firoz (NRC-3 / NRC-9).
- Frontend screens: Praneeth (NRC-39).
- Not built: thumbnails (`thumbnails.set`, 50 units), captions (`captions.insert`, 400 units and a
  broader scope), YouTube Analytics (separate API and scope), community posts (partner pilot),
  live streaming, `publishAt` (NRC-14 is the schedule authority).
