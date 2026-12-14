# The Meta ad account of a social set (NRC-51)

Builds on NRC-13 (`docs/meta-accounts.md`) and NRC-31's social sets (`docs/social-accounts.md`).
The "social set" in the ticket is NRC-31's social set: one ad account per set.

## Flow

1. A tenant admin clicks Connect ad account. The web app calls
   `POST /v1/marketing/integrations/meta/ads/connect` and sends the browser to `authorization_url`.
   This login asks only for `business_management`, `ads_read` and `ads_management`. The organic
   connect (`/integrations/meta/connect`) never asks for ads permissions and works without them.
2. Meta returns to the same callback as NRC-13 (`/webhooks/meta/oauth/callback`), so no second
   redirect URI is needed. The API swaps the code for a long-lived user token and lists the ad
   accounts the person can use: `/me/adaccounts`, plus `owned_ad_accounts` and
   `client_ad_accounts` of each Business portfolio from `/me/businesses`. It lands on
   `<return_path>?meta_connection=<id>&meta_connect=select_accounts`, or `failed` with
   `error_code` `no_ad_accounts`, `meta_error`, `login_cancelled` or `state_expired`.
3. `GET /integrations/meta/ads/connections/{id}` shows the ad accounts (only to the admin who
   started the login).
4. `PUT /social-sets/{set}/ad-account` with `connection_id` and `ad_account_id` binds one of them.
   The API asks Meta again for the token's permissions and the account's details, stores them,
   and keeps the token encrypted (`TokenCipher`, context `meta-ad-account:<tenant>:<id>`). The
   login's own copy of the token is deleted. Binding again replaces the set's ad account.
5. `GET /social-sets/{set}/ad-account` shows the stored state and capabilities.
   `POST .../ad-account/check` is the health check (below). `POST .../ad-account/disconnect`
   forgets the token and keeps the record as DISCONNECTED.

All of these need `membership:manage` (role admin). Other tenants' set ids answer 404. An ads
login cannot bind Pages and an organic login cannot bind an ad account (404).

Stored per ad account: `ad_account_id`, name, `currency`, `timezone_name`, `account_status`,
`disable_reason`, `spend_cap`, `amount_spent`, business portfolio, state, permissions, token
expiry. Money is Meta's number in the currency's basic unit (cents for USD); `spend_cap` null
means no cap.

## States

The NRC-13 states, decided by `app/services/meta_ads.py::derive_state`:

| State | When |
|---|---|
| PERMISSION_MISSING | `ads_read` or `ads_management` declined |
| TEST_ONLY | `META_APP_MODE=development` (staging now): only ad accounts of people with a role on the app |
| PENDING_APP_REVIEW | `META_ADS_ACCESS=in_review` (Advanced Access for ads permissions submitted) |
| CONNECTED | otherwise. Standard access through app roles is enough for NRC's own ad account, so no App Review is needed for go-live, even while `META_APP_MODE=in_review` for publishing |
| EXPIRED / REVOKED | the check finds the token expired or no longer accepted |
| DISCONNECTED | unbound in Marketing |

Capabilities: `read_ads` (usable and `ads_read`), `manage_ads` (usable and `ads_management`),
`can_deliver` (`manage_ads`, Meta reports `account_status` 1 ACTIVE, and the account spending
limit in Meta is not used up as of the last check), with `reasons` for each false.

## Health check

`POST /social-sets/{set}/ad-account/check` calls `debug_token`, `GET act_<id>` and
`GET act_<id>/ads?effective_status=["DISAPPROVED"]&fields=id,name,effective_status,ad_review_feedback`
(25 most recent). It returns `account_status` and `disable_reason` (numbers and names), the
refreshed state, and `recent_rejections` with Meta's review feedback. Without `ads_read` the
rejections are skipped. If Meta does not answer: 503 and nothing changes. A change of state,
account status, disable reason or missing permissions is written to `social_access_events` as
`AD_ACCOUNT_STATE_CHANGED`; binds and unbinds as `AD_ACCOUNT_BOUND` / `AD_ACCOUNT_UNBOUND`.

## No spending

Every call this feature makes is a GET: it never creates, edits, pauses or deletes ads, campaigns
or budgets. Running ads is NRC-52 (`docs/ads.md`), which reuses the bound account and its token;
its worker sweep is the only worker reader of `social_set_ad_accounts`. Tests use a fake Meta (`meta_graph` fixture) with a synthetic sandbox account and
never call the network; a unit test checks every Marketing API request is a GET. On staging the
ad account is a sandbox with no payment method and every ad paused.

## Settings

`META_ADS_ACCESS` = `standard` (default) | `in_review` | `advanced`. Everything else is NRC-13's
Meta settings. No new secret.

## Staging (not done here; needs people and deploys)

- Staging Meta app "NRC Connect Staging" (development mode). Its sandbox ad account is
  `2235656277295249` (no card, nothing can spend). Do not put this id in code or settings; an
  admin picks it in the ads login.
- Needs #33 (NRC-13) and #40 (NRC-31) merged and deployed to staging, with the Meta settings and
  `TOKEN_ENCRYPTION_KEY` in place.
- The admin who connects must have a role on the staging Meta app (Dinesh: Facebook developer
  role) and access to the sandbox ad account in the Business portfolio. In the app dashboard,
  add the Marketing API product so `ads_read` and `ads_management` can be requested.
- Then: create a social set, run the ads login, bind 2235656277295249, run the check, and keep
  the responses as evidence (expected state TEST_ONLY).

## Meta API version and sources

Graph/Marketing API `v26.0` (pinned by `META_GRAPH_VERSION`; Meta's reference shows v27.0 as
current). Checked 4 Dec 2026:

- AdAccount reference (fields, `account_status`, `disable_reason`, `spend_cap` in basic units):
  https://developers.facebook.com/docs/marketing-api/reference/ad-account/
- Not re-read this time, taken from the Marketing API reference as known: `/me/adaccounts`,
  `/{business}/owned_ad_accounts` and `client_ad_accounts`, the ad `effective_status` filter and
  `ad_review_feedback` shape (`{"global": {"<policy>": "<text>"}}`). The code reads them
  leniently (unknown fields ignored, review feedback kept only as text). Check them on staging.

## Payment state (NRC-62)

Every ad account read carries `payment`, worked out from Meta's `account_status` and
`disable_reason` as of the last check. The module never adds or moves money; `billing_url` opens
Meta's billing settings for the account.

| `payment.state` | Meta says | What happens |
|---|---|---|
| `OK` | `ACTIVE` | Ads can be turned on |
| `PAYMENT_FAILED` | `UNSETTLED`, `PENDING_SETTLEMENT`, `IN_GRACE_PERIOD`, or `DISABLED` for `RISK_PAYMENT` | Activate and resume refused (`AD_ACCOUNT_NOT_READY`, `details.payment_state`, `details.billing_url`) |
| `UNDER_REVIEW` | `PENDING_RISK_REVIEW` | Same |
| `DISABLED` | `DISABLED` for another reason | Same |
| `CLOSED` | `PENDING_CLOSURE`, `CLOSED` | Same |

Creating a paused ad, pausing and stop-all stay allowed in every state, so stopping spend never
waits on a fix. `spend_cap`, `remaining_before_cap`, `cap_used_pct` and `near_cap` (80% or more)
show spend against the account spending limit set in Meta; at 100% Meta pauses every campaign of
the account, so activate is refused then too, even on an ACTIVE account (`AD_ACCOUNT_NOT_READY`,
`details.payment_state` `OK`, `details.spend_cap_reached` true). A `spend_cap` of 0 is Meta's
"no limit".
