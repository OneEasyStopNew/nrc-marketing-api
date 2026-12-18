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
- facts must already be approved: `approved_by` and `approved_at` are required. `POST /studies`,
  a new snapshot and the script also need at least one approved claim; the CSV import does not
  (see Internal drafts);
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

## Internal drafts (option B, from the #94 review)

None of the eClinPro studies has approved claims yet, so the import lets a row in without
approved claims or required disclosures. That study is an **internal draft**:

- `GET /studies` and `GET /studies/{id}` show `internal_draft: true` and `missing_wording`
  (`approved_claims`, `required_disclosures`); the import report shows the same per row and
  counts them in `internal_drafts`;
- drafts (creatives) can be written and validated for it;
- image generation (`POST /jobs`: 409 `GENERATION_NOT_ELIGIBLE`), publishing (`POST
  /publications` and the dispatch worker: 409 `PUBLICATION_NOT_ALLOWED` / state `BLOCKED`) and
  ads (create and activate: 409 `AD_NOT_ALLOWED`) are refused with reason `STUDY_NOT_READY` and
  `details.missing`; `GET /creatives/{id}/generation-eligibility` says `STUDY_NOT_READY`;
- it stops being a draft when a later snapshot (the app's edit, or a re-import) brings both
  approved claims and required disclosures.

The study's latest snapshot decides, so a new snapshot that drops them makes it a draft again.
Required disclosures marked confirmed none (below) are not missing: that study is not a draft.

## Known, confirmed none or unknown

Each optional fact the rules read (`contact_url`, `compensation_statement`,
`required_disclosures`, `min_age`, `max_age`) is in one of three states in the snapshot facts:

| State | In `facts` |
| --- | --- |
| known | the field has a value |
| confirmed none | the field is empty (`null` or `[]`) and named in `confirmed_none` |
| unknown | the field is empty and not named in `confirmed_none` |

```json
"facts": {
  "contact_url": "https://example.org/migraine-study",
  "compensation_statement": null,
  "required_disclosures": [],
  "min_age": 18,
  "max_age": null,
  "confirmed_none": ["compensation_statement", "max_age"]
}
```

Here the contact and minimum age are known, the study pays nothing and has no upper age limit,
and the required disclosures are unknown (an internal draft). In code, `StudyFacts.unknown_facts()`
lists the unknown ones.

- API: list the field in `facts.confirmed_none`. A field with a value can't be listed (422).
- CSV: write `none` (any case) in the cell. An empty cell, or no such column, is unknown.
- A save or import that leaves `contact_url`, `compensation_statement`, `min_age` or `max_age`
  unknown is refused: 409 `STUDY_SNAPSHOT_REFUSED`, reason `UNKNOWN_FACTS`, with
  `details.unknown_facts`; an import row gets the same as its reason, so the file is not saved.
  Unknown required disclosures are let in, as an internal draft (option B).
- Snapshots stored before this have no `confirmed_none`, so their empty optional facts read as
  unknown. They stay as they are and keep working; saving or re-importing that study now needs
  each of those facts given or marked `none`.

## CSV columns

Header names are matched with case, spaces and punctuation ignored (`Recruitment Status` is
`recruitment_status`). Any other column refuses the whole file (422 `STUDY_FILE_REJECTED`,
`details.unknown_columns`); a column that looks like patient data (name, birth date, phone,
e-mail, address, subject, patient, MRN, SSN) is listed in `details.patient_data_columns`.

| Column | Required | Format |
| --- | --- | --- |
| `external_ref` | yes | the study's protocol number in eClinPro (the key the import matches on); single spaces allowed (`515-PNEUMO PCV`) |
| `title` | yes | |
| `recruitment_status` | yes | `recruiting` or `closed` |
| `condition` | yes | |
| `eligibility_summary` | yes | up to 1000 characters |
| `sites` | yes | one per line, or separated by `;` |
| `approved_claims` | no | one per line as `key: text`; keep the key the same across versions. Empty: the study is an internal draft |
| `required_disclosures` | no | same as claims. Empty: the study is an internal draft. `none`: the study has none |
| `language` | no | `en` (default) |
| `recruitment_starts_at`, `recruitment_ends_at` | no | `YYYY-MM-DD` (midnight UTC) or ISO 8601 with a zone; a month alone (`2027-12`) is refused |
| `min_age`, `max_age` | needed | whole years: `18` or `18 Years`; `6 Months` is refused (write `0`); `none` for no limit |
| `compensation_statement`, `contact_url` (https) | needed | the text or URL, or `none`; empty refuses the row |
| `protocol_number`, `sponsor` | no | |
| `source_ref` | no | the source version; derived from the row when left out |

`approved_by` and `approved_at` are given once for the file, in the request body.

## Filling the CSV from eClinPro and ClinicalTrials.gov

- `title`: the ClinicalTrials.gov brief title; eClinPro has none. Studies with no NCT number need
  one written.
- `recruitment_status`: eClinPro's recruiting flag (`active` is `recruiting`, `inactive` is
  `closed`). It wins when ClinicalTrials.gov says something else.
- `recruitment_ends_at`: leave it empty unless D&H gives an end date. The primary completion date
  is when the study ends, not recruitment.
- `approved_claims`, `required_disclosures`: leave them empty until D&H approves the wording; the
  study then comes in as an internal draft.
- `sites`: one row per protocol, every site it runs at, each with its clinic address.
- `source_ref`: leave it empty. The eClinPro study id never changes, so using it here would refuse
  every later edit.
- Sex has no column and ad targeting cannot limit it. A women-only study stays **out of the
  file** until that constraint can be enforced: as a draft it would become targetable as soon as
  its claims arrive.

## What stays out of the first batch

Held until D&H confirms them, so they are not in the file at all:

- protocols with no ClinicalTrials.gov match (no title or NCT number);
- a protocol that matched more than one registry entry;
- the women-only study (above).

## IRB number

The IRB number stays on the study's ad settings (NRC-65), not in the snapshot facts, so it is not
a CSV column. When it becomes required for publishing is NRC-67.
