# Connecting Facebook Pages and Instagram accounts (NRC-13)

## Flow

1. A tenant admin clicks Connect. The web app calls `POST /v1/marketing/integrations/meta/connect`
   and sends the browser to the returned `authorization_url` (a top-level navigation, not a popup
   fetch).
2. Meta asks the person to log in and choose Pages, then sends the browser to this API's
   `GET /webhooks/meta/oauth/callback`. API Gateway routes `/webhooks/*` without Cognito, so the
   OAuth `state` is the only credential there: `<tenant>.<secret>`, single use, 10 minutes. The
   database keeps only the secret's SHA-256.
3. The API swaps the code for a long-lived user token, reads the granted permissions and the Pages
   (with their linked Instagram accounts), and redirects the browser to
   `<WEB_APP_URL><return_path>?meta_connection=<id>&meta_connect=select_accounts`. Failures land
   with `meta_connect=failed` (see `error_code` on the connection).
4. The web app reads `GET /integrations/meta/connections/{id}` and shows the candidates. Nothing is
   bound until the same admin picks accounts with `POST .../connections/{id}/accounts`.
5. Only the encrypted Page token is kept for each bound account. The user token is deleted when
   binding completes; unfinished logins keep it encrypted until they expire.

Reconnect (`POST /channel-accounts/{id}/reconnect`) runs the same login and refreshes that one
account directly (`meta_connect=reconnected`). Disconnect keeps the account listed as
`DISCONNECTED`, deletes its token and stops new publishing. Posts that are already live are not
removed. Disconnect also closes any reconnect of that account still waiting for Meta
(`error_code=account_disconnected`), so an old login tab can't reconnect it afterwards; a
reconnect started after the disconnect works normally. A reconnect started at the same moment
as a disconnect lands on one side of it: either the disconnect closes it, or it waits for the
disconnect and starts after it. Reconnect start, disconnect and the callback all lock the
account before its login sessions, so they never deadlock.

## Account states

| State | Can publish | Meaning |
|---|---|---|
| CONNECTED | yes | Full grant, Meta app has Advanced Access (`META_APP_MODE=live`) |
| TEST_ONLY | yes, test accounts only | Meta app in development mode; only people with a role on the app |
| PENDING_APP_REVIEW | no | Permissions submitted for App Review (`META_APP_MODE=in_review`) |
| PERMISSION_MISSING | no | A permission was declined, or the person lacks the Page's Create content task |
| EXPIRED / REVOKED | no | Meta no longer accepts the token (`POST /channel-accounts/{id}/check`) |
| DISCONNECTED | no | Disconnected in Marketing |

## Meta app prerequisites (owner: whoever holds the Meta Business portfolio)

- A Meta app of type Business with the Facebook Login for Business product, and the content
  management use case for Pages and Instagram.
- Valid OAuth Redirect URI: `https://<api host>/webhooks/meta/oauth/callback` for each
  environment (staging and production are separate entries).
- Permissions, and nothing broader (no inbox, ads or insights; the ads permissions are a
  separate opt-in login, see `docs/meta-ads-accounts.md`):
  `business_management`, `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`,
  `instagram_basic`, `instagram_content_publish`. Instagram accounts need
  `pages_read_engagement` as well (Instagram API with Facebook Login, NRC-15).
  Meta's docs also show `instagram_content_publishing` for the last one; use the exact name the
  app dashboard lists.
- Optional, for post insights (NRC-45): `read_insights` (Facebook Page and post insights) and
  `instagram_manage_insights` (Instagram media insights). The login asks for them only with
  `META_INSIGHTS_SCOPES_ENABLED=true`, so leave it `false` until the Meta app has both. They are
  never in `missing_permissions`: an account that declines them connects and publishes as
  before, and the post insights job shows its posts as `PERMISSION_MISSING`. A granted one is
  kept in the account's `permissions`, so the job can use it.
- Instagram accounts must be professional (business or creator) and linked to a Facebook Page the
  person can manage.
- Until App Review and Business Verification pass, the app works only for people with a role on
  it (Standard Access). Add the test Page admins as app testers and keep `META_APP_MODE=development`.
- App id and secret go to Secrets Manager; the API reads them from its environment
  (`META_APP_ID`, `META_APP_SECRET`). `TOKEN_ENCRYPTION_KEY` is a separate secret.

## Deauthorize and data deletion callbacks (App Review)

Meta needs both URLs before App Review and before the app can go Live. Enter them in the App
Dashboard (Facebook Login for Business > Settings, and App settings > Basic > Data Deletion
Request URL). Staging, where `<api base>` is
`https://els0kigjmb.execute-api.us-east-1.amazonaws.com/stg`:

| Dashboard field | URL |
|---|---|
| Deauthorize callback URL | `<api base>/webhooks/meta/deauthorize` |
| Data Deletion Request URL | `<api base>/webhooks/meta/data-deletion` |

They are public (no Cognito) and served outside `/v1`, like the OAuth callback: API Gateway
already sends `/webhooks/*` (these paths and `GET /webhooks/meta/data-deletion/{code}`) to the
API through the `nrc-stg-webhooks` target group, so no gateway change is needed. Set `PUBLIC_API_BASE_URL` to the same `<api base>`; the deletion answer builds its
status URL from it. Without `META_APP_SECRET` both answer 501; without `PUBLIC_API_BASE_URL` the
deletion callback does.

Meta posts a form with one field, `signed_request`: `<signature>.<payload>`, both base64url,
the signature being HMAC-SHA256 of the encoded payload with the app secret. The API checks the
signature in constant time before reading the payload, accepts only `"algorithm": "HMAC-SHA256"`,
and refuses an `issued_at` older than 24 hours or in the future. Every failure is the same
`400 INVALID_SIGNED_REQUEST`. Logs keep only the outcome and a keyed hash of the user id
(`user_ref`), never the request, the id or a token.

The payload names one app-scoped user and no tenant. Since this change each account stores the
Meta user whose login connected it (`channel_accounts.provider_user_id`, never in API responses).
Accounts connected before it were matched to their login by the migration; one it could not match
is found only after a reconnect. Tenants are found with `provider_user_tenants()` (SECURITY
DEFINER, tenant ids only); the work then runs per tenant under RLS.

**Deauthorize** (someone removed the app): every Facebook Page and Instagram account their login
connected, in every tenant, becomes `DISCONNECTED` with its token wiped, so the dispatch gate
blocks scheduled posts (`ACCOUNT_NOT_PUBLISHABLE`). Their unfinished logins are closed
(`error_code=access_removed`) and the user tokens wiped; ad accounts bound with their login are
unbound. History records `ACCOUNT_DISCONNECTED` / `AD_ACCOUNT_UNBOUND` with actor
`meta:deauthorize`. Ads already running on Meta are not paused (no token left to do it).

**Data deletion**: the same (actor `meta:data-deletion`), then:

| Removed | Kept |
|---|---|
| Page and user tokens, the Meta user id on accounts, logins and ad accounts | The account rows (`DISCONNECTED`), so history that names them still reads |
| Login sessions' granted permissions and candidate lists (Page names, Instagram usernames) | Page and Instagram professional account names and ids: the business, not the person |
| | Publications, approvals, ad runs, social access history (`ACCOUNT_DATA_DELETED` is added) |

The answer is what Meta requires, `{"url": "<api base>/webhooks/meta/data-deletion/<code>",
"confirmation_code": "<32 hex>"}`. `GET` on that URL returns `{"confirmation_code", "status"}`
with status `received` or `completed`, nothing else. Requests are kept in
`data_deletion_requests` (no tenant, no personal data: `user_ref` is an HMAC of the id); the API
role can't read the table, only call three functions. A retry while a request is still
`received` gets the same code; a callback after it completed gets a new code and finds nothing
left to delete. Repeated deauthorize calls change nothing.

Sources: Meta's [Data Deletion Request Callback](https://developers.facebook.com/docs/development/create-an-app/app-dashboard/data-deletion-callback)
(signed_request parsing, the `url` / `confirmation_code` answer) and
[Manual login flow, Detecting When People Uninstall Apps](https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow)
(the deauthorize callback). Meta documents the payload only for deletion; deauthorize is assumed
to send the same `signed_request`, so check it once against the staging app.

## Capabilities

`capabilities` on each account says what this app can publish there now, with a `version` that
approval and publication records keep. Values Meta does not state are `null`, not guessed.
Instagram image limits (JPEG, up to 8 MB, 4:5 to 1.91:1, 2,200-character captions) come from
Meta's IG User Media reference. Instagram's daily publishing cap is read per account from
`content_publishing_limit` before every publish (NRC-15), because Meta's docs give two
different numbers. Since NRC-15 each network has its own version (since NRC-32: Facebook
`meta-v26.0-2026-12-02`, Instagram `instagram-v26.0-2026-12-03`); Instagram publishing:
[instagram-publishing.md](instagram-publishing.md); carousels, Stories and multi-photo posts:
[meta-formats.md](meta-formats.md).

Graph API version: `v26.0` (current as of Nov 2026). Bump `META_GRAPH_VERSION` and
`CAPABILITY_VERSION` together after checking Meta's changelog.

## Migration order with #35 (NRC-2)

This branch's `c4e81a7d93f2` and #32/#35's `7c41d2e9a8b0` both revise main's `4b7d2e9f1a63`, so
merging both gives two heads. The tables don't overlap. Every branch stacked on this one
(NRC-31, 14, 15, 32, 34, 35, 36, 37) chains from `c4e81a7d93f2`, so:

1. Merge #32 and #35 first (main's head becomes `9b3e5d71c2a4`).
2. Merge main into this branch and set `down_revision = "9b3e5d71c2a4"` (and the `Revises:` line)
   in `20261125_c4e81a7d93f2_channel_accounts.py`. Nothing in the stacked branches changes.
   If only #32 is in main by then, use `5d8f1c2a9e47` instead.

Checked on a test DB: one head, and upgrade/downgrade run cleanly from empty. A database that
already ran `c4e81a7d93f2` on the old parent would report head after the re-point but never get
#35's migrations, so check `alembic current` on the dev DB before applying it there.

### In the combined NRC-49 branch

The NRC-49 branch merges #32, #35, #43, #33, #31 and #44 and orders every migration in one chain
by re-pointing (no alembic merge revisions). The order and what to re-point when the PRs land in
main one by one: `docs/merge-order.md`.
