# Connecting X and publishing to it (NRC-71)

X accounts are rows in `channel_accounts` (channel `x`), so the shared account list, disconnect,
social sets, access groups, limits and the publish gate (NRC-13, NRC-31) work for them unchanged.
This ticket adds the X login, the token lifecycle, the capability record and a publish client the
NRC-14 scheduler calls. Video, threads of several posts and analytics are not in scope.

Checked against **X API v2** on 10 Dec 2026:
[OAuth 2.0 authorization code with PKCE](https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/authorization-code),
[create post](https://docs.x.com/x-api/posts/create-post),
[media upload](https://docs.x.com/x-api/media/quickstart/best-practices),
[rate limits](https://docs.x.com/x-api/fundamentals/rate-limits).

## Status: waiting for platform access

NRC does not have an X developer app with API access yet. Until it does:

- With no X settings, `POST /integrations/x/connect` answers 501 and `GET /channel-capabilities`
  shows X as `waiting_for_platform_approval`.
- X stays in `WAITING_FOR_PLATFORM_APPROVAL` (`app/services/channel_capabilities/__init__.py`):
  every X account shows `connection_state: waiting_for_platform_approval`, publish checks answer
  `ACCOUNT_NOT_PUBLISHABLE`, and `POST /publications` refuses X with `CHANNEL_NOT_SUPPORTED`.
- `X_ACCESS_MODE=waiting` (the default) stores connected accounts as `PENDING_APP_REVIEW` with the
  reason "Waiting for platform access"; the publish target refuses them with
  `reason: waiting_for_platform_access`.

When X access is granted: set the settings below, `X_ACCESS_MODE=test_only` for the test account
(`live` later), and remove X from `WAITING_FOR_PLATFORM_APPROVAL`.

## Setup (owner: whoever holds NRC's X developer app)

- An app in console.x.com, type "Web App" (confidential client), with OAuth 2.0 turned on.
- Callback URL: `https://<api host>/webhooks/x/oauth/callback`, per environment.
- Scopes requested: `tweet.read tweet.write users.read media.write offline.access`.
- Settings: `X_CLIENT_ID`, `X_CLIENT_SECRET`, `X_OAUTH_REDIRECT_URI`, `X_ACCESS_MODE`,
  `X_CONNECT_TTL_SECONDS`, plus the shared `WEB_APP_URL` and `TOKEN_ENCRYPTION_KEY`. In staging the
  client id and secret come from Secrets Manager (secret name `nrc/stg/x`, keys `client_id` and
  `client_secret`); the deploy workflow does not read it yet. See `.env.example`.

## Flow

1. Admin (`membership:manage`) calls `POST /integrations/x/connect` and sends the browser to
   `authorization_url`. The state is `<tenant>.<secret>`, single use, 10 minutes, stored only as
   SHA-256; the PKCE verifier (S256) is stored encrypted on the session.
2. X returns to `GET /webhooks/x/oauth/callback`. The API swaps the code (with the verifier and
   HTTP Basic client auth) for tokens, reads `/2/users/me` and redirects to
   `<web>/accounts?x_connection=<id>&x_connect=confirm_account` (or `failed&reason=...`).
3. The web app reads `GET /integrations/x/connections/{id}` and the same admin confirms with
   `POST .../confirm {"x_user_id"}`. The API refreshes once more, checks the account and binds it.
4. Reconnect: `POST /integrations/x/accounts/{id}/reconnect`, same flow; a different X account
   fails with `account_mismatch`. Check: `POST /integrations/x/accounts/{id}/check`.
5. Disconnect: the shared `POST /channel-accounts/{id}/disconnect` revokes the X token (best
   effort) and forgets it.

Tokens never leave the API. Only the refresh token is stored, encrypted and bound to the account
row. X access tokens last 2 hours and X rotates the refresh token on every use, so each check or
send refreshes under the account's row lock and stores the new token first. If X refuses it, the
account becomes `REVOKED` and needs a reconnect.

## Publishing (`app/services/x_publishing.py`)

`XPublisher.advance()` is a step machine like Threads': text, or text with one JPEG or PNG
(up to 5 MB). Text over 280 (X's weighted count: links 23, CJK and emoji 2) is refused with
`TEXT_TOO_LONG` before anything is sent; nothing is shortened.

- The image is uploaded first (`POST /2/media/upload`); a lost answer is retried, since an unused
  upload is invisible and expires after 24 hours.
- The post is sent only after the scheduler's `mark` callback has stored `post_requested`.
  `POST /2/tweets` returns the post id, stored as `post_id`.
- A timeout or 5xx after sending is `UNKNOWN`: never sent again. The next call looks for the post
  in the account's recent posts by its text; exactly one match publishes with that id, otherwise
  it stays `UNKNOWN` with `needs_operator`.
- `lookup()` reads a post by id (`GET /2/tweets/{id}`).

Approved creatives are Facebook drafts today and NRC-14 routes only Facebook and Instagram, so
nothing calls this publisher yet, the same as Threads, LinkedIn and YouTube.
