# Human approvals (NRC-12)

A reviewer approves the exact version they looked at. The approval is bound to a hash of
everything that would be published, and any later change makes it stale. Frontend samples are in
`contracts/examples/approvals.json`.

## Flow

1. `GET /creatives/{id}/approval-manifest?channel_account_id=<account>` (any reader). Returns
   the manifest for that account, its `manifest_sha256`, `blockers`, `adjudications_required`
   and `latest_sequence`. Without an account the manifest has `PLACEMENT_MISSING`.
2. `POST /approvals` (reviewers only, `Idempotency-Key`). Body: `creative_id`,
   `creative_version`, `channel_account_id` (the same account), `manifest_sha256`, `decision`
   (`APPROVE`, `REJECT`, `REQUEST_CHANGES`), `reason`, `adjudications`, `expected_sequence`
   (= `latest_sequence`).
3. `GET /creatives/{id}/approvals`. History, newest first, and the effective state.

The server rebuilds the manifest itself, under a lock on the creative row and a shared lock on
the study. Nothing the client sends counts as evidence: the hash only proves the reviewer saw
what the server has now.

| Refusal | When |
|---|---|
| 404 | creative or version not visible to the caller (other tenant, guessed id) |
| 403 `FORBIDDEN` | role without `approval:decide` (creator, admin, policy admin, publisher) |
| 403 `SELF_APPROVAL_NOT_ALLOWED` | the approver wrote any version up to this one or generated its image |
| 409 `APPROVAL_MANIFEST_MISMATCH` | the hash differs from the manifest built now (also: loaded for another account) |
| 409 `DECISION_CONFLICT` | `expected_sequence` is not the latest decision; `details.current_sequence` |
| 409 `APPROVAL_NOT_ALLOWED` | blockers (`PLACEMENT_MISSING` when APPROVE names no account), or adjudications missing or not allowed |

The same approver sending the same decision on the same manifest again gets the recorded one back
(`Idempotent-Replayed: true`), so a double click records one decision.

## States

```mermaid
stateDiagram-v2
    [*] --> NOT_REVIEWED
    NOT_REVIEWED --> APPROVED: APPROVE (no blockers, adjudications complete)
    NOT_REVIEWED --> REJECTED: REJECT
    NOT_REVIEWED --> CHANGES_REQUESTED: REQUEST_CHANGES
    APPROVED --> STALE: any change below, expiry, or a later decision
    STALE --> APPROVED: new APPROVE on the current manifest
    REJECTED --> APPROVED: creator edits, reviewer approves the new version
    CHANGES_REQUESTED --> APPROVED: creator edits, reviewer approves the new version
```

`effective.next_action`: `DISPATCH` (fresh approval), `REVIEW` (nothing blocks the current
version), `RESOLVE_BLOCKERS`, or `REVISE` (the current version was rejected or sent back).

## Manifest (`approval-manifest-v1`)

Hash: SHA-256 of the manifest as JSON with sorted keys, no whitespace, UTF-8, no NaN.

| Section | Fields |
|---|---|
| `creative` | id, version, `authors` (version writers and image generator) |
| `content` | prompt, caption, language, `script` (null: no video yet) |
| `placement` | channel, post_format, `channel_account_id` (the reviewer's choice), `audience`, `site`, `destination_url` (null until NRC-2, #32) |
| `asset` | id, checksum, S3 version id, mime type, size, width, height |
| `study` | study id, pinned snapshot id and version |
| `policy` | active bundle id and version |
| `validation_runs` | per required kind, the newest succeeded run that is current (active policy, input_hash of the content now), else the newest succeeded one: id, outcome, input_hash, policy version |
| `media_authorizations` | upload id, identifiable person, authorization ref, channels, expiry (empty: see below) |

## Gate rules

- The version is the current one; the study is recruiting and has no newer snapshot than the one
  the version pinned; the tenant has an active policy.
- Brief always, caption when there is one, image for `feed_image`: each needs a stored succeeded
  run of this version against the active policy version, with `input_hash` equal to the text now
  (`sha256("kind:text")`) or, for the image, the asset's `checksum_sha256`. No run:
  `VALIDATION_MISSING` / `IMAGE_NOT_VALIDATED`. Wrong policy or hash: `VALIDATION_STALE` /
  `IMAGE_NOT_VALIDATED`. No image: `IMAGE_MISSING`.
- Outcome `FAIL`, or any mandatory rule `FAIL`: `VALIDATION_FAILED`. Never adjudicable.
- Mandatory `UNABLE_TO_ASSESS`: `RULE_UNABLE_TO_ASSESS`. Never adjudicable (missing evidence).
- `NEEDS_REVIEW` rules and failed optional rules must each be adjudicated: `validation_run_id`,
  `rule_id`, a reason of at least 20 characters, optional evidence. Adjudicating anything else
  is refused (`invalid_adjudications`); there is no general override.
- An outcome stricter than the rule results give (e.g. `NEEDS_REVIEW` with every rule passed, or
  no outcome): `VALIDATION_UNRESOLVED`.
- A coverage gap that names no rule, or a rule the run has no result for (no policy context, no
  rules selected, a simulated model check): `VALIDATION_INCOMPLETE`. Never adjudicable. A gap on
  an optional rule with a result is only a warning.
- Brief and caption runs are stored by the validation worker (NRC-7, `POST /validations` answers
  202 and the worker stores the run). Until it has, the kind is `VALIDATION_MISSING`. A run
  queued under an older policy and stored later does not hide the current one.
- Uploaded media with a person (or unknown): needs an authorization ref, a channel it covers and
  an unexpired authorization.
- Placement: an approval covers one channel account. APPROVE without `channel_account_id`:
  `PLACEMENT_MISSING`. The account is part of the hashed manifest, so approving for another
  account needs a new decision (which supersedes the old one).

Settings: `APPROVAL_VALIDITY_DAYS` (default 30) and `APPROVAL_REQUIRE_SEPARATION` (default true;
false only in local and demo, other environments refuse to start).

## Invalidation

Approvals are never updated. Staleness is computed on every read and recorded in
`approval_invalidations` (one row per approval and reason, so recording twice is harmless).

| Change | Reason | Recorded by |
|---|---|---|
| Edit (new version: text, caption, later channel/format/language) | `CONTENT_CHANGED` | the edit, in its own transaction |
| New image for the version | `ASSET_CHANGED` | reconcile, dispatch guard |
| New validation run for the version | `VALIDATION_CHANGED` | reconcile, dispatch guard |
| Policy activated or retracted | `POLICY_CHANGED` | reconcile, dispatch guard |
| New study snapshot | `STUDY_CHANGED` | reconcile, dispatch guard |
| Study closed | `STUDY_CLOSED` | reconcile, dispatch guard |
| Media authorization expired | `MEDIA_AUTHORIZATION_EXPIRED` | reconcile, dispatch guard |
| Approval older than the validity period | `EXPIRED` | reconcile, dispatch guard |
| A later decision on the creative | `SUPERSEDED` | the next decision |

Reconcile: `uv run python -m scripts.reconcile_approvals [--tenant-id <id>]` as the database
owner, on a schedule. It checks approvals with no recorded invalidation and prints
`tenant=<id> invalidations=<n>`.

## Dispatch guard

`app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id, *, placement,
now=None)` is for NRC-14. Call it first in the dispatch transaction. It locks the creative row
(`FOR UPDATE`) and takes the study lock shared, rechecks freshness from the database and returns
a `DispatchClearance`: approval id, creative id and version, manifest hash, `asset_id`,
`asset_ids` (every approved media item in order: one for an image post, none for text) and the
approved `placement`. Record the dispatch in the same transaction and commit; edits and study
closures wait until then.

- Freshness is judged at the time read from the guard's clock after the locks are held, so an
  approval or media authorization that expires while the dispatch waits for a lock is refused.
  `now`, if passed, is a lower bound (the later of the two is used).
- Stale: records the invalidations, commits them and raises `APPROVAL_NOT_FRESH`.
- `placement` (`app.services.approval_placement.DispatchPlacement`: channel, channel account,
  audience, site, destination URL) is where the dispatch will publish. It must match the
  approved placement field by field, nulls included. No account on either side:
  `APPROVAL_PLACEMENT_MISSING` (`details.missing_from`, `details.fields`). Any difference:
  `APPROVAL_PLACEMENT_MISMATCH` (`details.fields`). Nothing is recorded (the approval still
  covers its own placement); the caller rolls back.

Study lock: the API role can't take row locks on studies (no UPDATE right), so it is a
transaction advisory lock (`app.services.study_locks`). Anything that inserts a study snapshot
(closure, new facts) must call `lock_study_for_change(db, study_id)` first in its transaction.

## Waiting on other tickets

- NRC-8: image validation is not stored by the API yet. Until it stores `IMAGE` runs (input_hash
  = asset checksum, against the active policy), every image creative shows `IMAGE_NOT_VALIDATED`
  and cannot be approved. There is no switch to skip this.
- #30 (Firoz): outbox events need a nullable `job_id`; approval and invalidation events come
  after it. Until then invalidation is synchronous on edit plus the reconcile script.
- NRC-13 (#33): the channel account id is taken as the reviewer sends it and bound by the hash,
  but not yet checked against connected accounts (there are none on this branch). A dispatch can
  only use it for that exact id, and NRC-14 publications can only name real accounts, so an
  unknown id clears nothing. When #33 is in main, binding the real account is one step: in
  `approvals.get_manifest` and `approvals.decide`, before `with_channel_account`, load the
  account (tenant, visible to the caller through NRC-31 groups, connected, same channel as the
  version) and answer 404 otherwise.
- NRC-2 (#32): audience, site and destination are null in the manifest. When #32 is in main,
  `approval_gate._version_state` reads them from the version row (`row.audience`, `row.site`,
  `row.destination_url`); the guard already compares them. The study import must call
  `lock_study_for_change` before inserting a snapshot.
- Uploaded media: an upload can't be attached to a creative version yet (assets lineage check),
  so `media_authorizations` is always empty. The expiry and channel rules are in place for when
  it can.
- NRC-14: scheduling calls the dispatch guard; if it dispatches from the worker, the worker role
  needs SELECT on approvals, INSERT on approval_invalidations and UPDATE on creatives. Its
  `ApprovalGuard` port must add the `placement` keyword (built from the publication: channel,
  `channel_account_id`, and the link it posts) and treat `APPROVAL_PLACEMENT_MISSING` /
  `APPROVAL_PLACEMENT_MISMATCH` like `APPROVAL_NOT_FRESH` (blocked, nothing sent).
