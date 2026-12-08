# Social sets, access groups and channel capabilities (NRC-31)

Builds on NRC-13's connected accounts (`docs/meta-accounts.md`). Nothing here talks to a
provider: no real provider access is needed, and tests use fakes only.

## What a tenant admin sets up

1. **Social sets** group the tenant's connected accounts, one set per brand or region
   (`POST /social-sets`, `PUT /social-sets/{set}/accounts/{account}`). An account is in at most
   one set. Moving it to another set changes only the binding: the account keeps its id, token,
   state, `connected_by` and history.
2. **Access groups** list tenant members (`POST /access-groups`,
   `PUT /access-groups/{group}/members/{user_sub}`). Only active members of the same tenant can
   be added; removing a membership removes it from every group.
3. **Grants** give a group `view` or `publish` on a set
   (`PUT /access-groups/{group}/grants/{set}`).

Admins are members with `membership:manage` (role `admin`); all writes above need it.

Each set can also have one Meta ad account (NRC-51, `docs/meta-ads-accounts.md`).

## Who can do what

| Caller | Sees accounts | Can publish |
|---|---|---|
| Admin | all accounts in the tenant | only through their own groups, like anyone |
| Member in a group with `view` on set S | S's accounts | no |
| Member in a group with `publish` on set S | S's accounts | yes, if their role has `publication:manage` and they have the post's study |
| Any member, account in no set | yes (as NRC-13 lists it) | no: nobody publishes to an account outside a set |

A group never adds a role, a study or another tenant. Ids of other tenants' or other groups'
sets and accounts answer 404, never 403, so they cannot be probed.

## Account availability

`GET /channel-accounts/{id}/capabilities` combines the network record with the account:

| availability | from |
|---|---|
| available | CONNECTED, and the network has at least one content type built |
| test_only | TEST_ONLY (Meta app in development mode; only app testers' accounts) |
| app_review_pending | PENDING_APP_REVIEW |
| scope_missing | PERMISSION_MISSING |
| expired / revoked | EXPIRED / REVOKED (NRC-13 check) |
| disconnected | DISCONNECTED |
| not_built | the network's connector has not shipped any content type yet |

`capability_stale` is true when the network record's version changed after the account was
connected or refreshed. A channel icon alone never means "can publish"; only `can_publish` does.

## History

`GET /social-access-events` (admin, newest first, filter by `account_id`, `social_set_id` or
`group_id`). Set, group, member and grant changes are written by the API. Account connect,
reconnect, state changes and disconnects are written by a database trigger on
`channel_accounts`, so every channel gets history without code. Reconnect keeps the same row:
NRC-13 refuses a login that does not offer the same Page/account (`account_not_offered`).

## Limits (no purchases)

An operator sets per-tenant limits; null means no limit:

```
uv run python -m scripts.set_social_limits --tenant-id <uuid> \
    --max-connected-accounts 10 --max-social-sets 3 --max-accounts-per-set 5 --by <who>
```

- A blocked addition answers 409 `SOCIAL_LIMIT_REACHED` with `details.limit`, `configured`,
  `used`, `requested` and `remedy`. Connect flows (NRC-13 bind, and reconnect of a disconnected
  account, which fails with `account_limit_reached`) are blocked the same way.
- Lowering a limit deletes nothing. `GET /social-limits` lists every limit the tenant is over.
- Checks take a per-tenant transaction advisory lock, so two concurrent additions cannot both
  take the last slot.

## Publish gate (for NRC-14 and every connector)

`app/services/dispatch_gate.py`:

1. At scheduling, call `evaluate(...)` for the scheduling user. Store the returned
   `DispatchAuthorization` with the publication.
2. Right before sending, call `check_dispatch(db, authorization, publication_ref=...)` on a
   tenant-bound session (the worker role has the grants it needs). It re-reads membership,
   role, study access, the account's set, group grants, account state and the network record,
   and writes DISPATCH_ALLOWED / DISPATCH_BLOCKED with the reason. The caller commits.
3. Block reasons: `ROLE_NOT_ALLOWED`, `STUDY_NOT_ALLOWED`, `ACCOUNT_NOT_IN_SET` (also when moved
   to another set), `GROUP_PERMISSION_MISSING`, `ACCOUNT_NOT_PUBLISHABLE`, `CAPABILITY_CHANGED`,
   `CONTENT_TYPE_NOT_AVAILABLE`, `ACCOUNT_NOT_FOUND`. A block needs a new approval and schedule.

`POST /publish-checks` runs the same check for the composer.

## How a new channel plugs in (Threads NRC-34, TikTok NRC-35, LinkedIn NRC-36, YouTube NRC-37, Pinterest NRC-33, Snapchat NRC-38)

No schema change per channel:

1. Add the channel's value to `AccountChannel` with the same spelling as `Network` in
   `app/schemas/channel_capabilities.py` (`threads`, `tiktok`, `linkedin`, `youtube`,
   `pinterest`, `snapchat`). `channel_accounts.channel` is a VARCHAR, so no migration.
2. Update the channel's record in `app/services/channel_capabilities/<network>.py` with the
   values you verified, set `enabled=True` on each content type you actually publish, bump
   `version`, and update its fingerprint in `tests/test_channel_capabilities.py`.
3. When an account connects or refreshes, store `RECORD.version` in
   `channel_accounts.capability_version`.
4. In the bind step, call `account_access.ensure_connection_capacity(...)` after the provider
   calls and before creating rows.
5. Store tokens with `TokenCipher` and the context `channel-account:<tenant>:<account>`, like
   NRC-13. Use OAuth state stored as a hash, the exact registered redirect URI, and PKCE (S256)
   where the provider supports it (TikTok: required for non-web clients).
6. Publish only through the NRC-14 scheduler and `dispatch_gate`. Sets, groups and permissions
   need nothing from the connector: new accounts appear outside any set until an admin adds them.

## Format matrix

"built" means this app publishes it now; otherwise it is what the provider's API allows.
Restricted means extra approval or allowlisting (see each record's `restrictions`). Generated from
the registry; `tests/test_channel_capabilities.py` checks this table matches it.

<!-- matrix:start -->
| Network | text | image | multi_image | video | short_video | story | link |
|---|---|---|---|---|---|---|---|
| facebook | supported, built | supported, built | supported, built | supported | supported, built | supported, built | supported |
| instagram | unsupported | supported, built | supported, built | supported | supported, built | supported, built | unsupported |
| threads | supported, built | supported, built | supported, built | supported, built | supported | unsupported | supported, built |
| tiktok | unsupported | supported, built | supported, built | supported, built | supported, built | unsupported | unsupported |
| linkedin | supported, built | supported, built | supported, built | supported | supported | unsupported | supported |
| youtube | restricted | restricted | unsupported | supported, built | supported, built | unsupported | unsupported |
| pinterest | unsupported | supported | supported | supported | supported | unsupported | supported |
| snapchat | unsupported | restricted | unsupported | restricted | restricted | restricted | restricted |
<!-- matrix:end -->

Sources and API versions (checked 1 Dec 2026) are in each record's `evidence`, `api_version` and
`verified_on` (`GET /channel-capabilities`). Meta: Graph API v27.0 is current; the app still pins
v26.0 (`META_GRAPH_VERSION`). Values the docs do not state are null. Unverified items: Facebook
text and video limits, LinkedIn post text limit, Pinterest media limits, TikTok minimum video
length, YouTube Analytics API details. YouTube (NRC-37): see docs/youtube.md.

## Pending (not done here)

- Real publishing and the scheduler: NRC-14 (Facebook, see `docs/publications.md`) enables
  Facebook text, image and short video (Page Reel); NRC-15 (`docs/instagram-publishing.md`)
  enables Instagram single image and Reels. NRC-32 (`docs/meta-formats.md`) enables Instagram
  carousels and Stories and Facebook multi-photo posts and Page Stories (record versions
  `meta-v26.0-2026-12-02`, `instagram-v26.0-2026-12-03`). Facebook long video and the connector
  tickets above follow. Threads text, image, carousel, video and link are enabled by NRC-34's
  publish client (see `docs/threads-accounts.md`). YouTube video and Shorts (NRC-37's upload
  client, driven by the NRC-14 scheduler) are also `enabled`. TikTok (NRC-35: photo,
  multi-photo and video, see docs/tiktok-accounts.md) and LinkedIn text, image and multi-image
  (NRC-36, `docs/linkedin-accounts.md`) are `enabled` in the matrix, but their sends still wait
  for the scheduler to call their publishers. Until they ship, only Facebook Page, Instagram and
  YouTube accounts can pass the gate.
- Invalidating unsent approvals when capabilities change: NRC-12 / NRC-14 act on
  `CAPABILITY_CHANGED`. This ticket provides the version and the block, not the approval records.
- Provider app review, audits and allowlists (Meta App Review, TikTok audit, LinkedIn Community
  Management API, Pinterest standard access, Snapchat allowlist): owners of each developer app.
- Staging evidence and the frontend screens (NRC-39, Praneeth).
