# Studies from the app (NRC-72)

Admins (capability `membership:manage`) add and update studies in the app. The screen and the
eClinPro export are NRC-73. Every path uses `app.services.study_import.save_snapshot`, the same
rules as `scripts.import_study_snapshot`:

- a study is found by its source id (`external_ref`, the study's protocol number in eClinPro, the key
  the import matches on);
- each save is one snapshot version, and snapshots never change: drafts, validation runs and jobs
  keep the snapshot they were made with;
- the same facts saved again are `unchanged` (nothing is written);
- an approved claim or disclosure keeps its approval record while its text is unchanged;
- facts must already be approved: `approved_by` and `approved_at` are required, and at least one
  approved claim;
- the app only saves real studies (`is_synthetic` false); synthetic fixtures stay with the script.

A study created in the app is given to every active member of the tenant (as
`scripts.grant_access` does). Each snapshot records who saved it and how: `recorded_by` (the
caller's user id) and `recorded_via` (`api`, `import` or `script`).

## Endpoints

| Call | What it does |
| --- | --- |
| `POST /v1/marketing/studies` | Create a study with snapshot version 1 (201). A source id that already has a study: 409 `STUDY_SNAPSHOT_REFUSED`, reason `STUDY_EXISTS`. Leave out `external_ref` for a study not in eClinPro; it gets `app-…`. |
| `POST /v1/marketing/studies/{id}/snapshots` | Save edited facts as the next version (201), or `unchanged` (200). Facts changed back to an older version's become a new version. |
| `POST /v1/marketing/studies/import` | Check an eClinPro CSV (`commit` false, the default) or save it (`commit` true). Saved only if no row is refused; otherwise no study is written. |
| `GET /v1/marketing/studies/imports` | Committed imports, newest first: who ran each, when, the file's sha256 (the file is not kept), the row counts and `refused_whole`. |

Every import sent with `commit` true leaves one append-only record in `study_import_runs`. A saved
file's record commits with its studies. A file refused whole (a refused row) keeps nothing, and
its record is then committed on its own. A dry run, or a file rejected with 422 before any row is
checked, leaves no record. The API may only read and insert these records.

`source_ref` (the source version) is optional on every call. Left out, the server derives it from
the content, so a re-run of the same file or the same edit reports `unchanged`.

## CSV columns

Header names are matched with case, spaces and punctuation ignored (`Recruitment Status` is
`recruitment_status`). Any other column refuses the whole file (422 `STUDY_FILE_REJECTED`,
`details.unknown_columns`); a column that looks like patient data (name, birth date, phone,
e-mail, address, subject, patient, MRN, SSN) is listed in `details.patient_data_columns`.

| Column | Required | Format |
| --- | --- | --- |
| `external_ref` | yes | the study's protocol number in eClinPro (the key the import matches on) |
| `title` | yes | |
| `recruitment_status` | yes | `recruiting` or `closed` |
| `condition` | yes | |
| `eligibility_summary` | yes | up to 1000 characters |
| `sites` | yes | one per line, or separated by `;` |
| `approved_claims` | yes | one per line as `key: text`; keep the key the same across versions |
| `required_disclosures` | no | same as claims |
| `language` | no | `en` (default) |
| `recruitment_starts_at`, `recruitment_ends_at` | no | `YYYY-MM-DD` (midnight UTC) or ISO 8601 with a zone |
| `min_age`, `max_age` | no | whole numbers |
| `compensation_statement`, `contact_url` (https), `protocol_number`, `sponsor` | no | |
| `source_ref` | no | the source version; derived from the row when left out |

`approved_by` and `approved_at` are given once for the file, in the request body.

## IRB number

The IRB number stays on the study's ad settings (NRC-65), not in the snapshot facts, so it is not
a CSV column. When it becomes required for publishing is NRC-67.
