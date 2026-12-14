# Connecting LinkedIn Pages and members, and the LinkedIn publish client (NRC-36)

Same shape as Meta (`docs/meta-accounts.md`) and plugged in as `docs/social-accounts.md` says:
channel `linkedin`, record `app/services/channel_capabilities/linkedin.py`, tokens encrypted on
`channel_accounts`, connection limits and the publish gate from NRC-31.

## Flow

1. A tenant admin calls `POST /v1/marketing/integrations/linkedin/connect` and sends the browser
   to `authorization_url` (LinkedIn's `/oauth/v2/authorization`). The OAuth `state` is
   `<tenant>.<secret>`, single use, 10 minutes; only the secret's SHA-256 is stored.
2. LinkedIn returns the browser to `GET /webhooks/linkedin/oauth/callback` (no Cognito token: the
   state is the credential). The API swaps the code for tokens, reads the member's **approved Page
   roles** (`/rest/organizationAcls?q=roleAssignee&state=APPROVED`) and the Page names
   (`/rest/organizationsLookup`), and redirects to
   `<WEB_APP_URL><return_path>?linkedin_connection=<id>&linkedin_connect=select_accounts`
   (or `failed`, see `error_code`).
3. `GET /integrations/linkedin/connections/{id}` lists only the Pages LinkedIn listed for that
   member. A Page where the member is not ADMINISTRATOR or CONTENT_ADMINISTRATOR is listed with
   `can_publish: false` (`org_role:ADMINISTRATOR_OR_CONTENT_ADMINISTRATOR`). Only the admin who
   started the login can read or use it; other tenants get 404.
4. `POST .../connections/{id}/accounts` binds the picked Pages. The token and the Page role are
   checked with LinkedIn again first, then the tenant's connected-account limit
   (`SOCIAL_LIMIT_REACHED`). A login binds once. The session's tokens are wiped.

An account's `provider_account_id` is its author URN: `urn:li:organization:<id>` for a Page,
`urn:li:person:<id>` for a member. Its token value is the access and refresh token together,
AES-GCM encrypted for that row (`channel-account:<tenant>:<account>`); neither ever reaches a
response or a log.

Member (personal profile) posting is off unless `LINKEDIN_MEMBER_POSTING=true`; only then are
`r_basicprofile` and `w_member_social` requested and the member offered as a candidate.

Other endpoints: `GET /integrations/linkedin/accounts/{id}` (author URN, API version, which
statistics are readable), `POST .../accounts/{id}/check` (refreshes the token when it has under
7 days left, reads its status with token introspection and the Page role again),
`POST .../accounts/{id}/reconnect` (same login, refreshes that row). Disconnect is the shared
`POST /channel-accounts/{id}/disconnect`. Meta's check and reconnect refuse a LinkedIn account
with 409 `ACCOUNT_PROVIDER_MISMATCH`.

## States

| State | Can publish | Meaning |
|---|---|---|
| TEST_ONLY | yes, designated test Pages | `LINKEDIN_APP_MODE=development` (Community Management Development tier) |
| PENDING_APP_REVIEW | no | `in_review`: Standard tier requested |
| CONNECTED | yes | `standard`: Standard tier granted |
| PERMISSION_MISSING | no | a permission was not granted, or the member lost the Page role |
| EXPIRED / REVOKED | no | the token and refresh token no longer work (check or dispatch found it) |
| DISCONNECTED | no | disconnected in Marketing; token deleted |

Availability and content types for the UI: `GET /channel-accounts/{id}/capabilities` (NRC-31).
Built now: text, image, multi-image (sent by the publication worker for an approved image list,
`docs/publications.md`). Video is uploaded and finalized by the client (tested) but
stays disabled in the registry until the app has a video media source (NRC-3 takes images
only). Article (link card) and documents are not built. Statistics: Page statistics are
permitted by `rw_organization_admin`; member statistics are not requested, so they are unknown,
never zero.

## Publishing (for NRC-14; no scheduler here)

`app/services/linkedin_publishing.py`, same pattern as Threads (NRC-34):

1. After `dispatch_gate.check_dispatch` allows the post, call
   `publish_target(db, tenant_id, config, api, account_id)` on a tenant-bound worker session. It
   refreshes the token if needed, asks LinkedIn for the token's status and the Page role again,
   commits any change, and raises `ACCOUNT_NOT_PUBLISHABLE` (with the state) when the account
   can no longer post. The worker may update only the token and state columns.
2. Call `LinkedInPublisher(api, media_reader).advance(target, post, progress)` and store
   `progress` after every call. At most one LinkedIn write per call: image `initializeUpload`
   (URN stored before the bytes are sent), PUT the file (video: one PUT per 4 MB part, then
   `finalizeUpload`), wait until every asset is AVAILABLE, arm, `POST /rest/posts`.
3. Outcomes: CONTINUE, WAIT (retry_after), RETRY_LATER (throttled or LinkedIn down; nothing was
   posted), UNKNOWN (may be live: never start a new publication; call again to reconcile),
   PUBLISHED (`post_urn`, kept for analytics), FAILED (nothing is live).
4. Duplicate command after success: returns PUBLISHED, sends nothing. A changed creative:
   FAILED `content_changed` before arming, UNKNOWN `needs_operator` after. A lost answer or a
   worker that died inside the post call: the Page's newest posts are read and matched (media
   URNs, or the exact text) before anything is sent again. Member posts cannot be read back
   (`r_member_social` is closed), so an unclear member submit stays UNKNOWN `needs_operator`.
   Expired upload links start that upload again (bounded); throttling and LinkedIn errors retry
   with jittered backoff, at most 5 in a row. The scheduler's lease must exceed `ARM_WINDOW`
   (2 minutes).

Text is sent as approved, escaped for LinkedIn's "little" format (reserved characters get a
backslash; `#word` stays a hashtag; mentions are not supported). LinkedIn's posts have no
documented text limit, so none is applied.

## Setup (owner: whoever holds the LinkedIn developer app and the company Page)

- A LinkedIn developer app verified by the company Page's super admin, with the **Community
  Management API** product (Development tier first, Standard tier after a screencast review).
- Authorized redirect URL: `https://<api host>/webhooks/linkedin/oauth/callback` per environment.
- Permissions requested: `rw_organization_admin`, `w_organization_social`,
  `r_organization_social`; with member posting also `r_basicprofile`, `w_member_social`. Use the
  exact names the app's Auth tab lists.
- Env: `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` (Secrets Manager), `LINKEDIN_OAUTH_REDIRECT_URI`,
  `LINKEDIN_API_VERSION` (default `202611`), `LINKEDIN_APP_MODE`, `LINKEDIN_MEMBER_POSTING`;
  `WEB_APP_URL` and `TOKEN_ENCRYPTION_KEY` are shared with Meta. Without them connecting answers 501.
- Programmatic refresh tokens only exist for apps LinkedIn enables them for. Without one, the
  account becomes EXPIRED after 60 days and must be reconnected.

## What is simulated, what waits

- Tests use a simulated LinkedIn (`tests/linkedin_fake.py`): OAuth, introspection, ACLs, lookup,
  Images, Videos and Posts, with throttling, lost answers and revoked access. No real call.
- **Pending on LinkedIn access**: the Community Management API application, a designated test
  Page, and the first real publish per format with a confirmed post URN (acceptance criterion 1).
  The Images API docs list ADMIN or DSC for Page-owned uploads; confirm a CONTENT_ADMINISTRATOR
  can upload on the test Page. Standard tier review is needed before `LINKEDIN_APP_MODE=standard`.
- **NRC-14**: the scheduler, publication records, idempotent commands, timezone/DST, cancelling,
  re-checking approval and policy versions, and partial multichannel success all live there; it
  calls `publish_target` and `LinkedInPublisher.advance`.
- **NRC-3**: video and document media sources (then enable video in the registry).
- **Frontend (Praneeth)**: the LinkedIn connect screen.

## Sources (Marketing version 202611, read 1 Dec 2026)

Posts, Images, Videos, Documents, MultiImage and little text format:
https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api (and
the sibling pages); organization access control and lookup:
https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/organization-access-control-by-role;
Community Management overview and app review;
versioning: https://learn.microsoft.com/en-us/linkedin/marketing/versioning; OAuth, refresh
tokens and introspection: https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow.
The full list is in the registry record's `evidence`. Linkedin-Version 202601 is sunset on
15 Jan 2027; bump `LINKEDIN_API_VERSION` and the record's `version` together.
