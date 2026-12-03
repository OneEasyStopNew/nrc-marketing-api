# Merge and migration order (NRC-49)

The NRC-49 branch combines the open PRs the demo needs. Every migration is in one chain: the
branches were re-pointed (`down_revision` and the `Revises:` line), never joined with an alembic
merge revision. `uv run alembic heads` shows exactly one head.

| # | PR / ticket | Revisions (oldest first) | Revises |
|---|---|---|---|
| 1 | main (with #30 NRC-4, #31 NRC-7, #48 NRC-3 cleanup, #54 NRC-3 videos) | ... `9b2e6d4f1a57` (job reuse key) → `f2eca7d3fca2` → `ea46d377f8cb` → `fcb0f851d9f2` (cleanup intents and cursors) → `a7c41e5b9d30` (video uploads) | |
| 2 | #32 NRC-2 | `7c41d2e9a8b0` → `e2a9c4f71b36` → `5d8f1c2a9e47` → `5711036cd794` | `a7c41e5b9d30` |
| 3 | #35 NRC-2 | `9b3e5d71c2a4` (study wording approvals) | `5711036cd794` |
| 4 | #43 NRC-12 | `e3b9c41d7a52` (approvals) | **re-pointed** `a7c41e5b9d30` → `9b3e5d71c2a4` |
| 5 | #33 NRC-13 | `c4e81a7d93f2` (channel accounts) | **re-pointed** `a7c41e5b9d30` → `e3b9c41d7a52` |
| 6 | #44 NRC-31 | `b7d1e4a9c352` (social sets, access groups) | `c4e81a7d93f2` |
| 7 | #44 NRC-14 | `2f8f82d7391c` (publications) | `b7d1e4a9c352` |
| 8 | NRC-49 | `d8a41f6c2b37` (worker grants for the approval guard, `publications.approval_id` FK, `simulated` flags) | `2f8f82d7391c` |

Branches merged into `feature/NRC-49-approval-guard` (merge commits, no rebase), last on
3 December after main took NRC-4 and NRC-7, in this order: `feature/NRC-2-wording-approvals`
(#35, which contains #32), `feature/NRC-12-approvals` (#43), `feature/NRC-13-meta-connect` (#33),
`feature/NRC-14-facebook-publishing` (#44, NRC-31 and NRC-14); then `origin/main` itself, twice
(#48, then #54), with #32's root re-pointed to main's head `a7c41e5b9d30` here.

## When the PRs land in main one by one

Every standalone PR branch starts its chain at main's head `a7c41e5b9d30` (once its round-4
merge of main is in). Merge in the table's order. Each PR keeps its own chain; only two files
change:

1. #32, then #35: no change (#32 chains from `a7c41e5b9d30`, #35 from #32).
2. #43: set `down_revision = "9b3e5d71c2a4"` and `Revises: 9b3e5d71c2a4` in
   `20261201_e3b9c41d7a52_approvals.py`.
3. #33: set `down_revision = "e3b9c41d7a52"` and `Revises: e3b9c41d7a52` in
   `20261125_c4e81a7d93f2_channel_accounts.py`.
4. #44 and NRC-49: no change.

If main takes another revision first (for example #36 NRC-8's `c5a8e3f7b1d2`), the root of the
next PR to land is re-pointed to the new main head instead; the rest of the chain stays as it is.

A database that already ran a re-pointed revision on its old parent reports head but never gets
the revisions now in front of it. Check `alembic current` on the dev and staging databases before
upgrading them; only upgrade, never downgrade a shared database.
