# Removing files from the media library (NRC-3)

For the web app's Remove dialog (`IN_DEVELOPMENT.mediaRemove`). Examples: `media-archive.json`.

Removing a file is an **archive** (soft delete). The file leaves the library and can't be used
for anything new, but nothing is deleted: drafts' history, validations and published posts that
point at it keep working, and it can be restored.

## Who can remove a file

- Callers with `media:archive` in `GET /me` capabilities: creators (files they added) and admins
  (any file in the studies they can access). Show the Remove action only when the capability is
  present.
- A creator acting on someone else's file gets `403 FORBIDDEN`. Reviewers, publishers and policy
  admins don't have the capability.

## Calls

1. `POST /v1/marketing/assets/{asset_id}/archive` with an optional body `{"reason": "..."}`
   (at most 500 characters, not blank). Returns `ArchiveState` with `archived` set.
2. `POST /v1/marketing/assets/{asset_id}/restore` (no body). Returns `ArchiveState` with
   `archived: null`.

Both are safe to repeat: archiving an archived file returns the archive already in effect, and
restoring a file that is in the library changes nothing. No `Idempotency-Key` or `If-Match`.

## Errors

- `409 ASSET_IN_USE`: a draft shows the file as its current image. `details.creatives` lists
  the draft ids. Tell the user to change or regenerate the draft's image first. Approvals and
  scheduled posts will block removal the same way once they exist.
- `404 NOT_FOUND`: another tenant's file, a file in a study the user can't see, or no such file.
- `422 VALIDATION_FAILED`: the reason is blank, too long or has control characters.

## Reading the library

- `GET /v1/marketing/media` leaves archived files out, as before.
- `GET /v1/marketing/media?include_archived=true` lists them too, with `archived` set
  (`archived_at`, `archived_by`, `reason`). It needs `media:archive`; others get `403`. Use it for
  a "Removed files" view with Restore.
- `GET /v1/marketing/assets/{asset_id}` still works for an archived file and shows `archived`, so
  older drafts and results can still open their image.

## Using a file

A new use of an archived file gets `409 ASSET_ARCHIVED` ("Restore it to use it again"). Today no
screen picks a library file for a new use; image validation and attachments will.
