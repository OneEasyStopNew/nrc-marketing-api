# One post to several accounts (NRC-68)

One reviewer approves a draft once for up to 10 channel accounts, and a publisher posts it to all
of them with one call. Each account still gets its own normal publication, with its own state,
outcome and retry. Samples: `contracts/examples/publication_batches.json`.

## Flow

1. `GET /creatives/{id}/approval-manifest?channel_account_ids=A&channel_account_ids=B` (repeat the
   parameter, up to 10, no repeats). Don't send it together with `channel_account_id` (422).
2. Show the manifest and its blockers. `POST /approvals` with `channel_account_ids` (the same
   accounts in the same order), `manifest_sha256` and `expected_sequence`.
3. `POST /publication-batches` (role `publisher`, `Idempotency-Key` required). The body is the
   `POST /publications` body with `channel_account_ids` instead of `channel_account_id`; every
   account must be covered by the approval. Answers `202` with the batch.
4. Poll `GET /publication-batches/{batch_id}`: `items` (one `PublicationSummary` per account, in
   request order) and `counts` (every `PublicationState`, zeros included). Only the publications
   on accounts the caller can see are listed and counted; `404` when the batch is not found, its
   creative is outside the caller's studies, or none of its accounts is visible.

`POST /publications` does not change. Every `PublicationSummary` now has `batch_id` (null for a
publication created on its own).

## Which accounts a draft can cover

- An **Instagram image draft** can also go to **Facebook Pages**: the same 1080x1080 JPEG works on
  both.
- A **Facebook draft** can't go to Instagram (Instagram takes no PNG and no links). The manifest
  shows blocker `ACCOUNT_FORMAT_NOT_SUPPORTED` with `channel_account_id` set to that account.
- If the active policy has a rule only for a network the draft was not checked against (say a
  Facebook-only rule for an Instagram draft that also goes to a Page), approval is blocked with
  `CHANNEL_RULES_NOT_CHECKED` (`rule_id`, `channel_account_id`).

Web: offer "drop this account" on both blockers.

## When the batch is refused (409)

If any account fails its checks, nothing is created. The answer is
`409 PUBLICATION_BATCH_NOT_ALLOWED` with `details.accounts`: one entry per failing account,
`{channel_account_id, reason, message, publication_id}`. `reason` is `ACCOUNT_NOT_AVAILABLE`,
`ACCOUNT_NOT_COVERED`, `PUBLICATION_EXISTS` (with `publication_id`), or the same block reason
`POST /publications` gives (e.g. `APPROVAL_NOT_FRESH`).
A problem with the approval itself (not found, stale, other version) is listed for every account.

Web: mark those accounts, let the user drop them, and send again with a **new** Idempotency-Key
(the body changed). Same key and same body returns the original batch with
`Idempotent-Replayed: true`.

## Retry is per account

Use `POST /publications/{id}/retry` (with `If-Match`) on the failed item only. Retrying the
Instagram post never touches the Facebook one, and an account that already posted is never posted
to again. There is no batch retry.

## Keeping old approvals valid

Approval hashes are SHA-256 over the manifest's canonical JSON, so a single-account manifest must
serialize byte for byte as before:

- One account (as `channel_account_id`, or a one-item `channel_account_ids`) gives the same
  `approval-manifest-v1` manifest and hash as today.
- Two or more accounts give `manifest_schema: approval-manifest-v2`: `placement.channel_account_id`
  is null and `placement.channel_accounts` lists `{channel_account_id, channel}` in order.
  `placement.channel` stays the network the draft was made for.
- `channel_accounts` is left out of the JSON (not `null`) in v1, so every recorded v1 hash still
  matches. For the same reason `channel_account_ids` is left out of the `POST /approvals`
  fingerprint when not sent.
- `ApprovalRead.channel_account_ids` lists every covered account for both versions (one for v1).
