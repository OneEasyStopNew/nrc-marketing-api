# Merge and migration order (NRC-49)

The NRC-49 branch combines the open PRs the demo needs. Every migration is in one chain: the
branches were re-pointed (`down_revision` and the `Revises:` line), never joined with an alembic
merge revision. `uv run alembic heads` shows exactly one head.

| # | PR / ticket | Revisions (oldest first) | Revises |
|---|---|---|---|
| 1 | main | `4b7d2e9f1a63` (provider in-flight) | |
| 2 | #32 NRC-2 | `7c41d2e9a8b0` → `e2a9c4f71b36` → `5d8f1c2a9e47` → `5711036cd794` | `4b7d2e9f1a63` |
| 3 | #35 NRC-2 | `9b3e5d71c2a4` (study wording approvals) | `5711036cd794` |
| 4 | #43 NRC-12 | `e3b9c41d7a52` (approvals) | **re-pointed** `4b7d2e9f1a63` → `9b3e5d71c2a4` |
| 5 | #33 NRC-13 | `c4e81a7d93f2` (channel accounts) | **re-pointed** `4b7d2e9f1a63` → `e3b9c41d7a52` |
| 6 | #44 NRC-31 | `b7d1e4a9c352` (social sets, access groups) | `c4e81a7d93f2` |
| 7 | #44 NRC-14 | `2f8f82d7391c` (publications) | `b7d1e4a9c352` |
| 8 | NRC-49 | `d8a41f6c2b37` (worker grants for the approval guard, `publications.approval_id` FK, `simulated` flags) | `2f8f82d7391c` |

Branches merged into `feature/NRC-49-approval-guard`, in this order (merge commits, no rebase):
`origin/feature/NRC-14-facebook-publishing` (base, with NRC-13 and NRC-31),
`origin/feature/NRC-13-meta-connect` (#33 review fixes), `feature/NRC-12-approvals` (#43 review
fixes), `feature/NRC-2-wording-approvals` (#35, which contains #32's fixes).

## When the PRs land in main one by one

Merge in the table's order. Each PR keeps its own chain; only two files change:

1. #32, then #35: no change (they already chain from `4b7d2e9f1a63`).
2. #43: set `down_revision = "9b3e5d71c2a4"` in `20261201_e3b9c41d7a52_approvals.py`.
3. #33: set `down_revision = "e3b9c41d7a52"` in `20261125_c4e81a7d93f2_channel_accounts.py`.
4. #44 and NRC-49: no change.

A database that already ran a re-pointed revision on its old parent reports head but never gets
the revisions now in front of it. Check `alembic current` on the dev and staging databases before
upgrading them; only upgrade, never downgrade a shared database.
