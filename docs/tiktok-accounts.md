# TikTok creator accounts and posting (NRC-35)

Builds on NRC-13 (`docs/meta-accounts.md`) and NRC-31 (`docs/social-accounts.md`). A TikTok
account is a `channel_accounts` row with channel `tiktok`, so lists, social sets, groups, limits
and the publish gate treat it like any other account.

## Connect flow

1. An admin calls `POST /v1/marketing/integrations/tiktok/connect` and sends the browser to
   `authorization_url` (`https://www.tiktok.com/v2/auth/authorize/`, scopes
   `user.info.basic,video.publish,video.upload`, `disable_auto_auth=1` so TikTok always shows
   which account is being granted).
2. TikTok returns the browser to `GET /webhooks/tiktok/oauth/callback`. The OAuth `state`
   (`<tenant>.<secret>`, single use, 10 minutes, only its SHA-256 stored) is the only credential
   there. The API swaps the code for tokens, reads `creator_info`, and redirects to
   `<WEB_APP_URL><return_path>?tiktok_connection=<id>&tiktok_connect=confirm_account`
   (or `failed`, with `error_code` on the connection: `login_cancelled`, `state_expired`,
   `tiktok_error`, `account_mismatch`).
3. The web app shows `GET .../connections/{id}` and the **same admin** confirms with
   `POST .../connections/{id}/confirm`. Only then is the account created. The tenant's
   connected-account limit (NRC-31) is checked here.
4. Access and refresh token are sealed together with `TokenCipher` (context
   `channel-account:<tenant>:<account>`); the login's copy is wiped on confirm.

PKCE: TikTok requires it only for mobile and desktop apps. This is a confidential server-side web
client (client secret, hashed one-time state) and Login Kit for Web documents no
`code_challenge`, so none is sent.

Reconnect (`POST .../accounts/{id}/reconnect`) runs the same flow; TikTok must sign in the same
creator (same `open_id`). Disconnect (`POST .../accounts/{id}/disconnect`) revokes the grant at
TikTok (best effort), then wipes the tokens and keeps the account as `DISCONNECTED`. The shared
`POST /channel-accounts/{id}/disconnect` also works but does not tell TikTok. Meta's check and
reconnect refuse TikTok accounts with `409 WRONG_CHANNEL`, and the reverse.

Tokens: the access token lasts about 2 hours and is refreshed when under 10 minutes are left.
TikTok replaces the refresh token on every refresh and the old one stops working, so a refresh
runs under the account's row lock and is committed before the new token is used. A refused
refresh marks the account `REVOKED` (or `EXPIRED` past the 180 days) and forgets the tokens.

## Account states and posting options

| State | Meaning |
|---|---|
| CONNECTED | Full grant and `TIKTOK_APP_AUDIT=audited` |
| TEST_ONLY | The TikTok app is unaudited: every post is private to the creator (SELF_ONLY), the creator's account must be private, at most 5 creators per 24 h |
| PERMISSION_MISSING | The creator unticked `video.publish` |
| EXPIRED / REVOKED | TikTok no longer accepts the grant; reconnect |
| DISCONNECTED | Disconnected here |

`POST /integrations/tiktok/accounts/{id}/check` is what the post screen calls when it opens
(TikTok requires fresh creator info there). It returns `privacy_level_options` (only the ones
the creator offers; only `SELF_ONLY` while unaudited), which interactions the creator disabled,
the longest video, and two separate modes:

- `direct_post`: AVAILABLE, PRIVATE_ONLY (unaudited), NOT_GRANTED or BLOCKED (with a reason:
  access gone, the creator is held back by TikTok, or a public account while unaudited).
- `upload` (send to the creator's TikTok inbox): AVAILABLE, NOT_GRANTED or BLOCKED.

The post screen must follow TikTok's content-sharing rules: show the nickname, no default
privacy, interaction toggles off by default, commercial-content disclosure off by default,
the Music Usage Confirmation (and the Branded Content Policy when branded) before the button,
a preview, and a note that processing takes a few minutes (frontend: Praneeth).

Format limits are in the registry record `app/services/channel_capabilities/tiktok.py`
(`GET /channel-accounts/{id}/capabilities`): video MP4/MOV/WebM up to 4 GB, 23-60 fps,
360-4096 px, up to 10 minutes (and the creator's own limit); photos JPEG/WebP up to 20 MB and
1080p, 1-35 per post, pulled from a verified URL only; video title 2,200 UTF-16 units, photo title
90 and description 4,000.

## Publish client for NRC-14

`app/services/tiktok_publishing.py`, the same step-machine pattern as Threads (NRC-34). No
scheduler here. Per send, on a tenant-bound session after `dispatch_gate.check_dispatch` allowed
it:

```python
target = await tiktok_accounts.load_publish_target(db, tenant_id, account_id, config, api)
step = await TikTokPublisher(api, verified_url_prefixes=config.verified_url_prefixes).advance(
    target, post, progress, save=store_progress, video=file_or_none
)
# store step.progress; act on step.outcome / retry_after / reconnect_required
```

- `TikTokPost` is the approved post: mode (`DIRECT_POST` or `MEDIA_UPLOAD`), media, title,
  privacy (no default), interactions, `is_aigc`, brand flags, the consent record. Its
  `fingerprint()` binds the approval; a different post is refused before sending.
- `load_publish_target` refuses (409 `ACCOUNT_NOT_PUBLISHABLE`) disconnected, revoked or
  unscoped accounts, 404s other tenants' ids, refreshes a due token and reads `creator_info`
  again. `check_creator` then refuses anything the creator does not offer: nothing is adjusted.
- `save` is awaited with `init_requested=True` before every init and with the `publish_id`
  before any chunk. A pulled post whose init answer was lost (or whose worker died inside init)
  stays `UNKNOWN` / `needs_operator` and is never sent again: TikTok has no lookup without a
  publish_id. A file upload starts over instead: TikTok cannot publish an upload that never got
  its last chunk. The last chunk is never sent if the bytes differ from the approved SHA-256.

| Outcome | Meaning | Counts as published |
|---|---|---|
| WAIT / CONTINUE | call again (after `retry_after`) | - |
| RETRY_LATER | nothing sent: throttled (1 min), quota (1 h, `spam_risk_too_many_posts`), TikTok down; bounded at 5 in a row | no |
| MEDIA_EXPIRED | sign fresh links for the same media, call again | no |
| ACTION_REQUIRED | inbox draft waits for the creator; poll hourly | no |
| USER_COMPLETED | the creator posted the inbox draft in TikTok | no (manual hand-off) |
| PRIVATE_ONLY | posted, visible to the creator only (unaudited app or SELF_ONLY) | no |
| PUBLISHED | Direct Post completed, visible beyond the creator; `post_ids` once moderation passes | **yes** |
| UNKNOWN | may be live; reconcile or a person checks; never resend | - |
| FAILED | not live; `error_code` says why | no |

`progress.counts_as_published` is true only for PUBLISHED. `lookup()` reads post ids later for
analytics.

## Setup (owner of the TikTok developer app)

- A TikTok developer app with Login Kit (Web) and the Content Posting API, Direct Post enabled,
  scopes `user.info.basic`, `video.publish`, `video.upload` approved.
- Redirect URI per environment: `https://<api host>/webhooks/tiktok/oauth/callback`.
- A verified domain or URL prefix for media pulls (photos need it), set in
  `TIKTOK_VERIFIED_URL_PREFIXES`. S3 presigned links on amazonaws.com cannot be verified: media
  must be served from our own verified host (e.g. a CloudFront path).
- Client key and secret in Secrets Manager (`TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`);
  `TOKEN_ENCRYPTION_KEY` and `WEB_APP_URL` are shared with Meta. Keep
  `TIKTOK_APP_AUDIT=unaudited` until TikTok's audit passes.

## What is simulated, and what waits

- Tests use a SIMULATED TikTok (`tests/fake_tiktok.py`) behind the real HTTP client: tokens,
  refresh rotation, revoke, creator info, inits, chunk upload, status and error codes. No test
  calls TikTok.
- Pending, needs real access: the TikTok developer app and its scope approval, a verified media
  domain, TikTok's audit (until then every post is private), and staging evidence of each
  format with a real test creator. Nothing here claims those.
- NRC-14: routing TikTok publications to the publisher, persisting `progress`, timezone and
  cancellation, the worker grants (`SELECT, UPDATE` on `channel_accounts` and
  `tiktok_account_profiles` for `marketing_worker`), and approval/policy rechecks before
  dispatch. NRC-31's dispatch gate already covers account, set and capability changes.
- Analytics needs the `video.list` scope (public videos only); not requested yet.

## Sources (checked 1 Dec 2026; Login Kit OAuth v2, Content Posting API v2)

- https://developers.tiktok.com/doc/login-kit-web
- https://developers.tiktok.com/doc/oauth-get-a-user-access-token
- https://developers.tiktok.com/docs/en/oauth-refresh-a-user-access-token
- https://developers.tiktok.com/docs/en/oauth-revoke-a-user-access-token
- https://developers.tiktok.com/doc/content-posting-api-get-started
- https://developers.tiktok.com/doc/content-posting-api-reference-query-creator-info
- https://developers.tiktok.com/doc/content-posting-api-reference-direct-post
- https://developers.tiktok.com/doc/content-posting-api-reference-upload-video
- https://developers.tiktok.com/doc/content-posting-api-reference-photo-post
- https://developers.tiktok.com/doc/content-posting-api-reference-get-video-status
- https://developers.tiktok.com/doc/content-posting-api-media-transfer-guide
- https://developers.tiktok.com/doc/content-sharing-guidelines
