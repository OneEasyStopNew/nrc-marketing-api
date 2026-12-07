# First real Facebook post on staging (Wed 9 Dec)

Goal: one generated image passes validation, a second person approves it, and a real post reaches
NRC's test Page. Staging runs `PUBLISHING_MODE=live`, `META_APP_MODE=development`,
`APPROVAL_VALIDITY_DAYS=1`. Nothing has posted to real Facebook before, so do the pre-flight
checks first.

```
API=https://els0kigjmb.execute-api.us-east-1.amazonaws.com/stg/v1/marketing
H='-H "Authorization: Bearer <cognito access token>" -H "X-Tenant-Id: <tenant>"'
```

`POST /creatives`, `/validations`, `/creative-jobs`, `/approvals` and `/publications` also need
`-H "Idempotency-Key: <new uuid>"`.

## People (four Cognito users, one tenant)

| Who | Role in the tenant | Does |
|---|---|---|
| Admin | `admin` | connects the Page, social set, access group |
| Creator | `creator` | creative, validations, image |
| Reviewer | `reviewer` (not the creator) | approves |
| Publisher | `publisher` | publishes, pauses |

The reviewer must not have written any version of the creative or started its image job
(`SELF_APPROVAL_NOT_ALLOWED`). Creator, reviewer and publisher need the study in their
membership. The person who connects the Page must be an admin of the test Page **and** have a role
(admin, developer or tester) on the Meta app.

## Pre-flight (Tue 8 Dec)

1. **Deploy this branch** (or set `HTTP_TIMEOUT_SECONDS=30` for the worker as a stop-gap). On
   221d713 the photo send times out after 5 s while Meta is still fetching the image, which ends
   as UNKNOWN with no post id.
2. **Bucket versioning (Prabhu):** `aws s3api get-bucket-versioning --bucket
   nrc-stg-media-694702802041` must say `Enabled`. Without it generated images have no stored
   version, image validation stores no run and approval is blocked (`IMAGE_NOT_VALIDATED`).
3. **Meta can read a signed URL (Prabhu):** from the connector-worker pod, sign a GET for any
   object under `generated-images/` (15 min) and `curl -I` it from a laptop outside the VPC:
   expect `200` and `Content-Type: image/png` or `image/jpeg`. A `403` means a bucket policy
   (VPC endpoint condition) or KMS key policy blocks the worker role's signature; Meta would
   fail the same way.
4. **Meta app (app admin, OctavoLab):** app in development mode; the six permissions
   `business_management`, `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`,
   `instagram_basic`, `instagram_content_publish` added to the app's use cases (the login asks for
   all six; one the app doesn't have makes the dialog fail with "Invalid Scopes"); redirect URI
   `https://els0kigjmb.execute-api.us-east-1.amazonaws.com/stg/webhooks/meta/oauth/callback`;
   the Page admin added as tester and has accepted the invite.
5. `GET $API/policies/active` answers 200 (an active policy), the study is recruiting today,
   `GET $API/publishing-controls` shows `"publishing_mode": "live"`, `"tenant_paused": false`.

## Steps

**1. Connect the test Page (admin)**

```
POST $API/integrations/meta/connect        {"return_path": "/accounts"}
```
Open `authorization_url` in the browser, log in as the Page admin, keep every permission ticked.
The browser lands on `/accounts?meta_connection=<id>&meta_connect=select_accounts`.
```
GET  $API/integrations/meta/connections/<id>          -> facebook candidate, missing_permissions: []
POST $API/integrations/meta/connections/<id>/accounts {"accounts": [{"channel": "facebook", "provider_account_id": "<page id>"}]}
GET  $API/channel-accounts                            -> state TEST_ONLY, can_publish true
```

**2. Social set and group (admin)**

```
POST $API/social-sets                          {"name": "NRC test Page"}
PUT  $API/social-sets/<set>/accounts/<account>
POST $API/access-groups                        {"name": "First post"}
PUT  $API/access-groups/<group>/members/<sub>  (reviewer and publisher)
PUT  $API/access-groups/<group>/grants/<set>   {"permission": "publish"}
```

**3. Creative (creator).** No `destination_url`: a post with a link is refused
(`APPROVAL_PLACEMENT_MISMATCH`). Keep it to prompt and caption.

```
POST $API/creatives  {"study_id": "<study>", "language": "en", "channel": "facebook",
  "post_format": "feed_image", "prompt": "<brief>", "caption": "<caption>"}
POST $API/validations {"creative_id": "<c>", "creative_version": 1, "input_kind": "brief"}
POST $API/validations {"creative_id": "<c>", "creative_version": 1, "input_kind": "text"}
GET  $API/validations/<run>                     -> outcome PASS (brief must PASS)
POST $API/creative-jobs {"creative_id": "<c>", "creative_version": 1, "kind": "image_generation"}
GET  $API/jobs/<job>                            -> SUCCEEDED, result_asset_id
POST $API/validations {"creative_id": "<c>", "creative_version": 1, "input_kind": "image", "asset_id": "<asset>"}
GET  $API/validations/<run>                     -> outcome PASS
```
Don't edit the creative after this point: an edit makes a new version and the image and runs no
longer count.

**4. Approve (reviewer), same day as publishing (approvals last 1 day)**

```
GET  $API/creatives/<c>/approval-manifest?channel_account_id=<account>
     -> blockers [], manifest.asset.s3_version_id not null, manifest_sha256, latest_sequence
POST $API/approvals {"creative_id": "<c>", "creative_version": 1, "channel_account_id": "<account>",
  "manifest_sha256": "<hash>", "decision": "APPROVE", "reason": "First staging post",
  "adjudications": [], "expected_sequence": <latest_sequence>}
     -> 201, approval_id
```
NEEDS_REVIEW rules must be listed in `adjudications` (reason of 20+ characters).

**5. Publish now (publisher)**

```
POST $API/publications {"publish_now": true, "creative_id": "<c>", "creative_version": 1,
  "approval_id": "<approval>", "approval_manifest_hash": "<hash>",
  "channel_account_id": "<account>", "content_type": "image", "asset_id": "<asset>"}
     -> 202, state QUEUED
GET  $API/publications/<p>   (every few seconds)
     QUEUED -> VALIDATING -> SUBMITTING -> PROCESSING -> PUBLISHED
```

**6. Confirm.** PUBLISHED with `simulated: false`, `provider_post_id` `<page id>_<post id>`,
`permalink_url` from Meta, and the attempt's `provider_trace_id`. Open the permalink logged in
as someone with a role on the Meta app: while the app is in development mode, nobody else sees
the post. Worker log: `publication accepted by provider` and `metric=publication.delivery_confirmed`.

## If it goes wrong

| You see | Means | Do |
|---|---|---|
| 409 `PUBLICATION_NOT_ALLOWED` at step 5 | `details.reason` says which check | fix that and post again; nothing was sent |
| BLOCKED `ACCOUNT_TOKEN_INVALID` / `ACCOUNT_PERMISSION_MISSING` | Meta 190 / 10, 200-299 | reconnect the Page (step 1, `POST /channel-accounts/<id>/reconnect`), then `POST /publications/<p>/retry` |
| FAILED `PROVIDER_REJECTED`, `state_message` ends `{"meta_code": 324}` (or 100) | Meta could not use the image URL | pre-flight 3, then retry |
| QUEUED `PROVIDER_RETRY` / `ACCOUNT_BACKOFF` | throttled (4, 17, 32, 613, 368) or transient | it retries itself with backoff |
| UNKNOWN | Meta may have the post | never repost; `docs/runbooks/publication-unknown.md` |

**Stop everything:** `POST $API/publishing-controls/pause {"reason": "..."}` (publisher; the next
dispatch step waits, nothing is cancelled), `POST .../resume` to lift it. All tenants:
`PUBLISHING_MODE=off` in `values-staging.yaml` and redeploy. A queued post can also be withdrawn
with `POST /publications/<p>/cancel` (`If-Match`).

**Take the post down:** the app cannot delete posts. Delete it on the Page (Meta Business Suite).

## Known risks, most likely first

1. Send timeout on 221d713 (fixed on this branch, pre-flight 1).
2. Unversioned media bucket blocks approval (pre-flight 2). Not checkable from code.
3. Meta can't fetch the signed URL (bucket policy, KMS) or rejects it; the error is 324/100
   (FAILED, safe to retry) or code 1 "unknown error" (UNKNOWN, check the Page).
4. "Invalid Scopes" in the login dialog if the app lacks an Instagram permission (pre-flight 4).
5. Live image validation (Textract + Bedrock) has not stored a PASS on staging yet; a
   NEEDS_REVIEW image needs adjudication, a FAIL needs a new image.
6. The generated image must be JPEG/PNG under 10 MB (`MEDIA_TOO_LARGE` otherwise).

## Sources (checked 7 Dec 2026, Graph API v27.0; the app pins v26.0, same endpoints)

- Page photos: https://developers.facebook.com/docs/graph-api/reference/page/photos/
- Pages posts guide: https://developers.facebook.com/docs/pages-api/posts
- Post node (`permalink_url`, `is_published`): https://developers.facebook.com/docs/graph-api/reference/post
- Error codes: https://developers.facebook.com/docs/graph-api/guides/error-handling
- App modes (dev-mode content visible to app roles only): https://developers.facebook.com/docs/development/build-and-test/app-modes
- Facebook Login for Business (`scope` still allowed for user tokens): https://developers.facebook.com/docs/facebook-login/facebook-login-for-business/
