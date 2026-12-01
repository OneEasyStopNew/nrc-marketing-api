# Human approvals (NRC-12)

A reviewer approves the exact version they looked at. The approval is bound to a hash of
everything that would be published, and any later change makes it stale. Frontend samples are in
`contracts/examples/approvals.json`.

## Flow

1. `GET /creatives/{id}/approval-manifest` (any reader). Returns the manifest, its
   `manifest_sha256`, `blockers`, `adjudications_required` and `latest_sequence`.
2. `POST /approvals` (reviewers only, `Idempotency-Key`). Body: `creative_id`,
   `creative_version`, `manifest_sha256`, `decision` (`APPROVE`, `REJECT`, `REQUEST_CHANGES`),
   `reason`, `adjudications`, `expected_sequence` (= `latest_sequence`).
3. `GET /creatives/{id}/approvals`. History, newest first, and the effective state.

The server rebuilds the manifest itself, under a lock on the creative row and a shared lock on
the study. Nothing the client sends counts as evidence: the hash only proves the reviewer saw
what the server has now.

| Refusal | When |
|---|---|
| 404 | creative or version not visible to the caller (other tenant, guessed id) |
| 403 `FORBIDDEN` | role without `approval:decide` (creator, admin, policy admin, publisher) |
| 403 `SELF_APPROVAL_NOT_ALLOWED` | the approver wrote any version up to this one or generated its image |
| 409 `APPROVAL_MANIFEST_MISMATCH` | the hash differs from the manifest built now |
| 409 `DECISION_CONFLICT` | `expected_sequence` is not the latest decision; `details.current_sequence` |
| 409 `APPROVAL_NOT_ALLOWED` | blockers, or adjudications missing or not allowed |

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
| `placement` | channel, post_format, `channel_account`, `audience`, `site`, `destination_url` (null until NRC-13 / NRC-2) |
| `asset` | id, checksum, S3 version id, mime type, size, width, height |
| `study` | study id, pinned snapshot id and version |
| `policy` | active bundle id and version |
| `validation_runs` | latest succeeded run per required kind: id, outcome, input_hash, policy version |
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
- Outcome `NEEDS_REVIEW` with no rule a reviewer may settle: `VALIDATION_UNRESOLVED`.
- Uploaded media with a person (or unknown): needs an authorization ref, a channel it covers and
  an unexpired authorization.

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

`app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id)` is for NRC-14. Call
it first in the dispatch transaction. It locks the creative row (`FOR UPDATE`) and takes the
study lock shared, rechecks freshness from the database and returns what may be published
(version, manifest hash, asset id). Record the dispatch in the same transaction and commit; edits
and study closures wait until then. If the approval is stale it records the invalidations,
commits them and raises `APPROVAL_NOT_FRESH`.

Study lock: the API role can't take row locks on studies (no UPDATE right), so it is a
transaction advisory lock (`app.services.study_locks`). Anything that inserts a study snapshot
(closure, new facts) must call `lock_study_for_change(db, study_id)` first in its transaction.

## Waiting on other tickets

- NRC-8: image validation is not stored by the API yet. Until it stores `IMAGE` runs (input_hash
  = asset checksum, against the active policy), every image creative shows `IMAGE_NOT_VALIDATED`
  and cannot be approved. There is no switch to skip this.
- #30 (Firoz): outbox events need a nullable `job_id`; approval and invalidation events come
  after it. Until then invalidation is synchronous on edit plus the reconcile script.
- NRC-13: channel account, null in the manifest.
- NRC-2 (#32): audience, site and destination, null in the manifest; the study import must call
  `lock_study_for_change` before inserting a snapshot.
- Uploaded media: an upload can't be attached to a creative version yet (assets lineage check),
  so `media_authorizations` is always empty. The expiry and channel rules are in place for when
  it can.
- NRC-14: scheduling calls the dispatch guard; if it dispatches from the worker, the worker role
  needs SELECT on approvals and UPDATE on creatives.
