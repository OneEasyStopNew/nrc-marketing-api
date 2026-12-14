# Running a published post as a Meta ad (NRC-52)

A publisher turns an approved Facebook post that NRC-14 has already published into a Meta ad on
the social set's ad account (NRC-51). Everything is created PAUSED. Nothing spends until a second
person with `approval:decide` activates it. Frontend samples: `contracts/examples/ad_runs.json`.

## API

Money is in the currency's basic unit (cents for USD). Commands that change a run need
`If-Match: "<version>"`; creation needs `Idempotency-Key`.

| Call | Who | What it does |
|---|---|---|
| `PUT /studies/{id}/ad-settings` | admin (`membership:manage`) | Monthly spend cap, currency, optional IRB number (null or left out when the study has none), optional `apply_url` (the study's page on NRC's Apply to Study site, host in `ADS_APPLY_HOSTS`, else 409 `APPLY_LINK_NOT_ALLOWED`). `If-Match` once the row exists. Audited. |
| `GET /studies/{id}/ad-settings` | readers of the study | |
| `POST /ad-runs` | publisher | `publication_id`, `audience` (`site_key`, `radius_miles`, `age_min`, `age_max`), `budget_type` (`DAILY`/`LIFETIME`), `budget_amount`, `start_at`, `end_at`, optional `campaign_code`. `201` with the run, PAUSED (or FAILED/UNKNOWN, see below). |
| `GET /ad-runs`, `GET /ad-runs/{id}`, `GET /ad-runs/{id}/events` | readers | Only runs of visible studies; others are 404. Reading never calls Meta. |
| `GET /ad-runs/{id}/results` | readers | NRC-63: spend, impressions and clicks of the run's ad from NRC-54's synced figures, with its `apply_url` and `campaign_code`. `days_synced: 0` before the first sync. `recruitment`: NRC's imported leads, screened and enrolled for the run's code (every day) and cost per enrolled, `NOT_REPORTED` until imported (see Recruitment results). Top-level `leads` is deprecated, kept for Web #27 through the rollout: always `recruitment.leads` (null while `NOT_REPORTED`, never 0 for unknown). |
| `POST /ad-runs/{id}/activate`, `.../resume` | approver, not the creator | Sets ad, ad set, then campaign ACTIVE. |
| `POST /ad-runs/{id}/pause` | publisher or approver | No `If-Match`: stopping spend never waits for a reload. Pauses the campaign. |
| `POST /ad-runs/{id}/budget-change` | publisher | Asks for a new amount (same type). Nothing changes on Meta yet. |
| `POST .../budget-change/approve` | approver, not the requester | Checks the cap again and sets the ad set's budget. |
| `POST .../budget-change/reject` | approver or the requester | Drops the request. |
| `POST /ad-runs/{id}/retry` | publisher | FAILED: continues from the failed step. |
| `POST /ad-runs/{id}/reconcile` | publisher | UNKNOWN: asks Meta, never resends. |
| `GET /ad-controls`, `POST /ad-controls/stop`, `POST /ad-controls/lift` | publisher, approver or admin | Tenant emergency stop: pauses every run that may be delivering and blocks activation. Lifting resumes nothing. |

With `ADS_MODE=off` (the default) every ad command answers `501`.

## Checks before anything is sent to Meta

In order: the post is visible, `PUBLISHED`, on Facebook, not simulated, with a real post id; no
other run for it (`AD_RUN_EXISTS`); the tenant is not stopped; the NRC-12 approval guard still
passes (a stale approval is refused here, before any write); the study is recruiting and has a
monthly spend cap set (`SPEND_CAP_MISSING`); the post's link is allowed (below); dates and budget
are within the bounds; the social set has an ad account that can be managed (`AD_ACCOUNT_MISSING`,
`AD_ACCOUNT_NOT_READY`) in the same currency as the cap; the audience passes NRC-53's seam; the
monthly cap holds. Refusals are `409 AD_NOT_ALLOWED` with `details.reason`, or `422
AD_INPUT_INVALID`, or `409 SPEND_CAP_EXCEEDED` with the month and the numbers.

The IRB number is optional (NRC-65, decided 7 Dec): NRC's regulatory team handles IRB by email,
so a missing IRB number never blocks an ad. When set it is stored with the study's ad settings
and copied into the run's `CREATE_REQUESTED` event; otherwise that field is `null`.

## States

```
CREATING --(campaign, ad set, creative, ad all made)--> PAUSED <--> ACTIVE
CREATING --(Meta refused a step)--> FAILED --retry--> CREATING
any Meta call --(answer lost)--> UNKNOWN --reconcile--> where Meta says it is
```

Each Meta call first commits a claim (`pending_operation`, `pending_step`, a claim id and the
time), then calls Meta, then stores the id. If the answer is lost the run is UNKNOWN and keeps the
claim. Reconcile waits `ADS_IN_FLIGHT_GRACE_SECONDS`, then looks the object up by its name
(`NRC-<run id> <step>`): found, its id is stored; not found, the step runs again. For a live
change it reads the campaign status and the ad set budget. Nothing is ever created twice.

A pause takes over any claim. If a pause lands while an activation is in flight, the pause wins
and the activation puts the campaign back to PAUSED.

If Meta does not confirm a pause, the run is never reported PAUSED. What happens depends on
Meta's answer:

- **Retryable** (the answer is lost or times out, Meta is not reachable, throttling codes such as
  4, 17 and 613, or Meta's transient codes 1 and 2): the run is `UNKNOWN` with `state_code`
  `PAUSE_UNCONFIRMED` and `pending_operation` `PAUSE`. The worker's sweep pauses it again, no
  sooner than `ADS_IN_FLIGHT_GRACE_SECONDS` after the last try so two sweeps never send it
  together, until Meta confirms. Then it is `PAUSED` and the `PAUSED` event has
  `confirmed_after: PAUSE_UNCONFIRMED`.
- **Refused for good** (any other Meta error, for example a permission or parameter error, or an
  invalid token), on a stop that was already unconfirmed or on the worker's own stop (stop-all or
  ended recruitment, even while the run was `ACTIVE`): the run is `UNKNOWN` with `state_code` `PAUSE_REFUSED`, no pending
  operation, `operator_action` `PAUSE_IN_ADS_MANAGER`, and a `state_message` that starts with
  what to do and ends with Meta's reason (for an invalid token it says to reconnect the ad
  account first). The worker stops retrying it, also while the tenant's ads are stopped or the
  study no longer recruits. The `META_REFUSED` event carries Meta's code,
  subcode and message. Once the operator has paused it in Meta Ads Manager and pressed Pause
  again, it is `PAUSED` with `confirmed_after: PAUSE_REFUSED`.

An activation that runs into either case answers `409 AD_RUN_STATE_CONFLICT` with
`details.state_code` `PAUSE_UNCONFIRMED` or `PAUSE_REFUSED`. Nothing is ever activated by the
retry.

`may_be_spending` is true while the ad may deliver: `ACTIVE`, or `UNKNOWN` with
`ACTIVATION_UNCONFIRMED`, `PAUSE_UNCONFIRMED` or `PAUSE_REFUSED`.

**Web:** while `may_be_spending` is true and the run is `UNKNOWN`, show "May still be spending"
with `state_message`, and keep Pause available. With `PAUSE_UNCONFIRMED`, refresh until `PAUSED`.
With `operator_action` `PAUSE_IN_ADS_MANAGER`, show it as an action for the operator: pause the
campaign in Meta Ads Manager, then press Pause again.

## Two people

Activation, resume and budget approval need `approval:decide` and a different person from the
creator (activation) or the requester (budget). `SECOND_PERSON_REQUIRED` (403) otherwise. Who and
when are stored on the run and in `ad_run_events`. Every event of a run carries the run's
`simulated` label in its details; only the tenant's controls (study ad settings, stop) have none.

In a tenant with one-person mode on (NRC-65), a login holding every role (`acts_alone` in
`GET /context`) may activate and resume its own run and approve its own budget change. The
`ACTIVATED` (or `RECONCILED`) and `BUDGET_CHANGED` events then carry `one_person_mode: true`, with
the same user as creator and actor, or as `requested_by` and `approved_by`. Logins with fewer
roles still need a second person.

## Monthly cap

`app/services/ad_budget.py`. Calendar months in UTC. For each month a run overlaps:

- lifetime budget L: L in full;
- daily budget D: `ceil(D × days × 5/4)`, with `days = ceil(overlap / 24 h) + 1`. Meta may spend
  up to 25% over a daily budget, and its days follow the ad account's time zone, hence the extra
  day.

All runs of the study that can still spend, paused ones included (only a FAILED run with no ad set
on Meta is left out), are added per month with the new budget. Any month over the cap refuses. The
check holds a lock on the study's settings row so two requests cannot both pass. It uses committed
budgets, not Meta's reported spend (that is NRC-54).

Example: $20/day for 7 days in one month is `(7 + 1) × 2000 × 1.25 = 20,000` cents.

## Auto-pause

The connector worker, every `ADS_SWEEP_INTERVAL_SECONDS` (live mode only), pauses runs that may be
delivering when the study's latest snapshot is closed or past its end date, or the tenant is
stopped, and retries every pause Meta has not confirmed (`UNKNOWN` with a `PAUSE` claim, keeping
the run's `pause_reason`). Audited with `actor` null and `reason` `RECRUITMENT_ENDED`,
`EMERGENCY_STOP` or the retried pause's reason. The worker
gets `SELECT, UPDATE` on `ad_runs`, `INSERT` on `ad_run_events`, `SELECT` on `tenant_ad_controls`
and `social_set_ad_accounts` (that one granted by NRC-54's migration), and `EXECUTE` on `ad_runs_to_pause(batch)`.

## Audience (NRC-53)

`app/services/ad_audience.py`: `AudiencePolicy.check(tenant_id, study_id, request)` returns the
audience or refuses with `details.reason = AUDIENCE_NOT_ALLOWED`, `details.rule` and
`details.evidence` (an object). `StudyAudiencePolicy` is what `build_audience_policy` returns. An
ad targets a radius around a site and an age range, nothing else: no interests, behaviours,
custom or lookalike audiences, and no language targeting. Meta's `advantage_audience` is 0, so
Meta cannot widen the ages, and the campaign sends no special ad category (Meta has none for
health; compliance confirms this once, see below).

Rules, checked in this order (`AudienceRule`):

| Rule | Refused when | Evidence |
|---|---|---|
| `SITE_PRESET_UNKNOWN` | `site_key` is not in `ADS_SITE_PRESETS` | `site_key`, `known_site_keys` |
| `SITE_NOT_IN_STUDY` | the preset's `label` is not one of the study's `sites` (trimmed, case-insensitive), or the study lists none | `site_key`, `site_label`, `study_sites` |
| `RADIUS` | outside `ADS_AUDIENCE_MIN/MAX_RADIUS_MILES` (1–50 whole miles) | `radius_miles`, `min`, `max` |
| `AGE_RANGE` | outside `ADS_AUDIENCE_MIN/MAX_AGE` (18–65, 65 means 65+) or min above max | `age_min`, `age_max`, `meta_min`, `meta_max` |
| `STUDY_AGE_RANGE_MISSING` | the study's facts have no `min_age` or `max_age` | `study_id`, `snapshot_id` |
| `AGE_RANGE_EMPTY` | the study's range holds no age ads may target (for example 10–17, or a study that starts at 65) | the study and allowed ranges |
| `AGE_OUTSIDE_STUDY` | the request is wider than the study's range cut to 18–64 (an ad cannot send 65, see below) | the request, the study range, `allowed_min`, `allowed_max` |
| `AUDIENCE_INTERESTS_NOT_ALLOWED` | any interest is supplied (the API takes none: this is the closed default) | `interest_count` only |
| `AUDIENCE_INTEREST_DENIED` | only when `ADS_INTERESTS_ALLOWED=true`: an interest holds a deny term as a whole word | `interest`, `matched_term` |

- **Study facts are those of the creative version being run** (its `study_snapshot_id`), not the
  study's latest snapshot, so a later edit of the study cannot widen what was approved.
- **A request outside the range is refused, never narrowed**, so the stored run and the Meta ad
  set are exactly what the user asked for and saw.
- **An ad never sends 65.** Meta reads 65 as "65 and over", so sending it would reach people above
  the study's top age. The highest age an ad sends is 64 (or the study's top age when that is
  lower), for a study of 18–65, 40–70 or 18–75 alike. Participants of 65 and over cannot be
  reached by age, and a study that starts at 65 cannot be advertised (`AGE_RANGE_EMPTY`). Needs
  confirmation with Vishnu (Dinesh's review of this PR).
- **A study without an approved age range is refused**, not given 18–64. A study states both
  ages, so there is no open-ended study that would justify sending 65.
- **Site names must match.** An `ADS_SITE_PRESETS` label must equal a site name in the study's
  facts (`sites`) or the preset cannot be used for that study. NRC supplies the coordinates for
  Miami Bird Rd, Doral, West Palm Beach and Tamarac; nothing is invented here.
- **Interests stay closed** until Vishnu supplies the deny list. Opening them also needs an
  interests field on `AdAudienceInput`, which does not exist.

## Ad copy (NRC-53)

The ad is the published Page post, so its copy is the approved caption and headline, and the words
rendered on the image (`image_text`), which a viewer reads as part of the ad. When an ad is
created, after the approval check and before anything is written, `app/services/ad_copy.py`
checks that copy again and refuses with `details.reason = AD_COPY_NOT_ALLOWED`, `details.rule` and
`details.evidence` `{field, excerpt, explanation, policy_rule}`:

| Rule | Policy rule | Refused when |
|---|---|---|
| `AD_COPY_PERSONAL_ATTRIBUTE` | CH-01 (Meta personal attributes, NRC control CTRL-02) | the copy asks or states the viewer's condition: "Do you have `<the study's condition>`", "your `<condition>`", "are you struggling with ...", "diagnosed with ..." |
| `AD_COPY_PAYMENT_EMPHASIS` | REC-06 | an amount ("$500") or "get paid" / "earn paid": the same pattern validation uses |

The text is matched in one canonical form (`app/services/canonical_text.py`): NFKC, format
characters such as the zero-width space dropped, other-script decimal digits written as ASCII
digits, any whitespace run read as one space. So hidden characters, full-width or small-form
currency signs and look-alike letters and digits do not hide a phrase. Validation's phrase rules
(`rules.py`, REC-01 to REC-06) use the same form, so validation and the paid-copy check agree.
`evidence.excerpt` (and a validation finding's `text_span` and excerpt) is always the original
text the author wrote, hidden characters included, never the canonical form. This is a floor, not
the compliance review: it catches clear wording and misses
paraphrases, synonyms ("hypertension" for "high blood pressure") and a shorter name than the
study's ("diabetes" for "Type 2 diabetes"). It
does **not** refuse the third person ("Adults with high blood pressure can join"), which is the
study's own approved wording; whether paid use should refuse it is a product decision for Vishnu
(needs confirmation). English only: Spanish copy needs an approved Spanish bundle first.

Activate and resume run the approval check again (`activate(resume=True)`), so an approval that
went stale after creation stops them, and they run the copy check and the audience rules again on
the stored run: a run made before these rules existed, or under NRC-52's preset policy, is refused
at activation with the same `details.reason` and `details.rule`, and stays paused.

**Not closed here:** the ad runs the post **as it is on Facebook**. A Page admin who edits the
caption on Facebook after publishing changes what runs and NRC never sees it; closing that needs
reading the post's text from the Graph API and comparing it with the approved version.

## Link, CTA and campaign code (NRC-63)

Meta finding: an ad built from an existing post (`object_story_id`) shows the post as it is. The
API does not reliably add a link or a call-to-action button to an existing Facebook post (the
`call_to_action` field is documented for existing Instagram posts). A traffic objective without
a link and CTA is refused (error 2446383).

So a **link ad is its own copy of the approved post**: the creative carries
`object_story_spec.link_data` (an unpublished Page post) with the approved caption as `message`,
the approved image as `picture`, the apply link as `link` and an `APPLY_NOW` call to action whose
link equals `link` (Meta's rule). The organic post stays as published; NRC-14 is unchanged.

Where the link comes from:

1. The post's own `destination_url`, when the version has one (host in `ADS_APPLY_HOSTS`, else
   `APPLY_LINK_NOT_ALLOWED`). NRC-14 still refuses publishing such a version organically.
2. Otherwise the study's `apply_url` from its ad settings (set by a tenant admin).
3. Neither: the run promotes the post for engagement (`OUTCOME_ENGAGEMENT` / `POST_ENGAGEMENT`).

A link ad needs a text or single-image post. A post with its own link that is anything else is
refused (`APPLY_LINK_NEEDS_IMAGE_POST`); with only the study's apply page, such a post runs for
engagement. With a link the run is `OUTCOME_TRAFFIC` / `LINK_CLICKS`.

- What the copy carries is fixed when the run is created, re-read with NRC-14's own content checks
  (`check_content`), so it is exactly what the approval covered: `ad_message`, and the stored
  image's bucket, key and version on the run.
- The image URL Meta fetches is signed when the creative step runs, valid
  `ASSET_URL_TTL_SECONDS`, and never stored, logged or returned. If it can't be signed the run is
  FAILED with `MEDIA_STORAGE_UNAVAILABLE` before Meta is called; `retry` continues.
- `campaign_code` is sent as the creative's `url_tags` (`nrc_cc=<code>`, param from
  `ADS_CAMPAIGN_CODE_PARAM`), which Meta appends to clicked links. Without one in the request the
  module makes `nrc-<first 12 hex of the run id>`. A code without a link is refused.
- Leads per code: NRC Connect's recruitment module keeps `nrc_cc` on every lead and reports
  counts per code and stage, as described under Recruitment results.

## Recruitment results (NRC-54, NRC-63)

Decided 10 Dec (Prabhu): NRC Connect's own recruitment module (the patient front door release,
16 stages from lead to enrolled, each lead carrying its ad's campaign code) is the system of
record. Marketing never depends on a feed from NRC's current systems.

What is stored: per campaign code (`nrc_cc`) and day, how many people reached each stage group:
`lead`, `contacted`, `screened`, `enrolled`, `not_eligible`, `lost`. Totals only: no name,
contact detail, birth date, MRN or any other patient field is accepted or stored. A day's counts
are not a funnel (someone enrolled today may have been a lead last week), so they only have to
be 0 or more. Examples: `contracts/examples/recruitment_results.json`.

### One writer

Every row is written by `app.services.recruitment_writer.write_totals`, and every row and run
carries a `source` (enum, with a DB check):

| `source` | Caller | When |
|---|---|---|
| `recruitment_module` | `recruitment_stages.record_stage_counts` | NRC Connect's module, once it is live |
| `manual_import` | the import endpoints below | an admin's stop-gap, off by default |

The writer takes counts per code, day and stage group, nothing else. Its rules are the same for
both callers:

- **Day**: the ad account's reporting day, in its time zone, the same days as the spend rows
  (`ad_daily_metrics.metric_date`). The module sends moments; `reporting_days` turns each into
  the day of the code's ad account (the code's earliest ad run, its ad account's
  `timezone_name`, worked out in Postgres like the spend sync). A file sends the day itself.
  A day after that account's today is refused.
- **Ads made outside the app**: a code on no ad run in the tenant is skipped and listed in
  `unknown_campaign_codes`; the rest go ahead.
- A code and day twice in one run refuses the run. Nothing is saved from a refused run.
- A row **replaces** the code's totals for that day (never adds), so the same run twice writes
  nothing. Every run (dry runs and refused files too) is audited in
  `recruitment_result_imports`; every change adds a revision with before and after.

### Stage mapping

`app/services/recruitment_stages.py` holds `STAGE_GROUPS`, the one mapping from the 16 eClinPro
stage names to the six groups. Adding stages needs no migration. **The stage names are not
known yet** (asked of Prabhu, 10 Dec): the mapping is an empty TODO, so any stage the module
sends is refused with `UnmappedRecruitmentStageError` (`RECRUITMENT_STAGE_UNMAPPED`, nothing
written) instead of being counted in a guessed group. A strict xfail test turns red once the 16
are filled in, as a reminder to drop the mark.

### Manual import (admins, off by default)

Off unless `RECRUITMENT_IMPORT_ENABLED=true` (staging sets `"false"`). While off, both import
endpoints answer 501 `RECRUITMENT_IMPORT_DISABLED`, and nothing is saved or audited.

| Call | Who | What it does |
|---|---|---|
| `POST /recruitment-results/import/csv?label=...&dry_run=true` | admin | The CSV file is the request body, `Content-Type: text/csv`, UTF-8, at most 512 KiB / 5000 rows. Returns the run report. |
| `POST /recruitment-results/import` | admin | The same as JSON: `{"label": "...", "dry_run": true, "rows": [{"campaign_code": ..., "date": ..., "lead": ..., ...}]}`. Counts may be numbers or strings. |
| `GET /recruitment-results/imports?before&limit` | admin | Every write run, newest first: imports (applied, dry runs, refused files) and module writes, with `source`, who and when. Readable while the import is off. |
| `GET /recruitment-results?from_date&to_date&campaign_code&cursor&limit` | readers | Stored `counts` of the codes on runs you can see, by day then code, with `source`, version, who recorded them and the run. |
| `GET /recruitment-results/summary?from_date&to_date&study_id` | readers | Per study and per site (the run's site preset): spend of the runs' ads, totals of their codes, cost per enrolled. One item per currency. |

CSV format (header names in any order, case and spaces ignored; nothing else allowed):

```
campaign_code,date,lead,contacted,screened,enrolled,not_eligible,lost
nrc-3f6b2c1e8d4a,2026-12-15,14,9,6,2,3,1
nrc-3f6b2c1e8d4a,2026-12-16,9,5,4,1,1,0
```

- `date` is `YYYY-MM-DD`, the ad account's day. Counts are whole numbers from 0 to 10,000,000.
- `label` is your name for the figures (e.g. `December export`), kept on the run.
- `dry_run` defaults to true and reports each row as `created`, `updated` (with `previous`),
  `unchanged`, `skipped` or `refused` (with `reasons`), saving nothing.

| Result | When |
|---|---|
| 200 `outcome: APPLIED` | Saved (also when every row was unchanged or skipped). |
| 200 `outcome: DRY_RUN` | Checked, nothing saved. |
| 200 `outcome: REFUSED` | A row was refused: invalid date or count, a day in the future, or the same code and day twice. Nothing saved. Skipped rows never refuse a run. |
| 422 `RECRUITMENT_FILE_REJECTED` | The whole file: `details.reason` is `PATIENT_DATA_COLUMNS` (a column whose name looks like patient data: name, birth, DOB, phone, e-mail, address, zip, subject, patient, participant, MRN, SSN, ...; listed in `patient_data_columns`), `COLUMNS_NOT_AGREED` (`unknown_columns`, `missing_columns`, `duplicate_columns`), `NOT_CSV` (not UTF-8 CSV or not `text/csv`), `NO_HEADER`, `ROW_LENGTH`, `EMPTY`, `TOO_MANY_ROWS` or `TOO_LARGE`. `details.import_id` is its audit entry. |
| 501 `RECRUITMENT_IMPORT_DISABLED` | `RECRUITMENT_IMPORT_ENABLED` is off. |
| 403 | Not an admin. |

### Where the totals show

`recruitment` object, the same shape everywhere: `leads`, `screened` and `enrolled` are the
`lead`, `screened` and `enrolled` groups, whichever source wrote them.

- `GET /ad-runs/{id}/results`: the run's code, every day; cost per enrolled over the ad's spend.
- `GET /social-sets/{set}/ad-spend`, `.../ad-campaigns`, `.../ads` (admin): the codes of the ad
  runs on that ad account, campaign or ad, over the window's days. On the summary, spend counts
  only the campaigns of those runs.
- `GET /recruitment-results/summary`: per study and per site.

`status: NOT_REPORTED` (counts and cost null) means nothing was recorded for those codes and
days: show "not reported yet", never 0. `cost_per_enrolled` is `spend / enrolled`, null with 0
enrolled or no synced spend. A code shared by two runs counts once in a study or site.
`days_reported` counts distinct dates with totals across the codes (two codes reporting the same
date are one day); leads, screened and enrolled add up across the codes.

Web: the import screen only where the import is on (a 501 means hide it); the run history
(`.../imports`) shows `source`; `recruitment` next to spend on the ad run, campaign and ad
screens.

## Meta calls (Marketing API, pinned `META_GRAPH_VERSION=v26.0`; v27.0 is current)

| Step | Call |
|---|---|
| Campaign | `POST act_<id>/campaigns`: `objective`, `special_ad_categories=[]`, `is_adset_budget_sharing_enabled=false`, `status=PAUSED` |
| Ad set | `POST act_<id>/adsets`: `daily_budget` or `lifetime_budget`, `start_time`, `end_time`, `billing_event=IMPRESSIONS`, `bid_strategy=LOWEST_COST_WITHOUT_CAP`, targeting (custom location radius in miles, ages, `advantage_audience: 0`), `status=PAUSED` |
| Creative | `POST act_<id>/adcreatives`: `object_story_id`, `url_tags`; a link ad sends `object_story_spec` (`page_id`, `link_data`: `link`, `message`, `picture`, `call_to_action` `APPLY_NOW`) instead of `object_story_id` |
| Ad | `POST act_<id>/ads`: `adset_id`, `creative`, `status=PAUSED` |
| Lookup | `GET act_<id>/<edge>?filtering=[name EQUAL]`, matched again on our side |
| Pause, activate, budget | `POST <object id>` with `status` or the budget field; `GET <object id>` to reconcile |

Every call uses the ad account's encrypted token as a Bearer header with `appsecret_proof`. No
token is ever in a URL, response or log.

- **Special ad category**: required, sent empty. Meta has no health or clinical-trial category.
  The 15-mile minimum, the 18–65 lock and the zip ban apply only to housing, employment, credit
  and politics, not to us.
- **Health policy**: since January 2025 health-and-wellness advertisers get limited lower-funnel
  optimisation. Ad text must not imply a person has a condition (personal attributes policy). That
  is the approval's job (NRC-12), not this code's.
- **Rate limits**: codes 4, 17, 32, 613, 80000, 80003, 80004 and 80014 become
  `META_RATE_LIMITED`. An ad set's budget can change about 4 times an hour.
- **Lost answers**: Meta has no idempotency key, so a timeout or Meta's unknown error (codes 1, 2)
  after sending becomes UNKNOWN and is settled by lookup.

Sources: developers.facebook.com/docs/marketing-api/reference/ad-account/campaigns/,
.../audiences/special-ad-category/, .../marketing-api-changelog/version24.0,
.../reference/ad-account/adsets/, .../audiences/reference/basic-targeting,
.../reference/ad-creative/, .../error-reference/, .../overview/rate-limiting,
.../overview/authorization, and
transparency.meta.com/policies/ad-standards/objectionable-content/privacy-violations-personal-attributes/.

## Settings

| Setting | Default | |
|---|---|---|
| `ADS_MODE` | `off` | `off`, `simulator` (never production, labelled `simulated: true`; staging used it for NRC-65's evidence before #91 made it live; it keeps ad objects in one API process's memory, so the chart refuses it with more than one API replica or an HPA, and a restart or deploy empties it: runs made before then are refused by the simulator, so make new ones), `live` (needs `META_APP_SECRET` and `TOKEN_ENCRYPTION_KEY`) |
| `ADS_SITE_PRESETS` | `{}` | JSON: `{"doral": {"label": "...", "latitude": "25.8195", "longitude": "-80.3553"}}` |
| `ADS_AUDIENCE_MIN_AGE` / `ADS_AUDIENCE_MAX_AGE` | 18 / 65 | each 18–65 (the database checks it), min not above max |
| `ADS_AUDIENCE_MIN_RADIUS_MILES` / `ADS_AUDIENCE_MAX_RADIUS_MILES` | 1 / 50 | each 1–50 whole miles, min not above max |
| `ADS_INTERESTS_ALLOWED` | `false` | closed; see Audience |
| `ADS_INTEREST_DENY_TERMS` | empty | comma separated, lower-cased, no duplicates; used only when interests are allowed |
| `ADS_APPLY_HOSTS` | empty | Comma-separated hosts an apply link (the post's own, or a study's `apply_url`) may point to |
| `ADS_CAMPAIGN_CODE_PARAM` | `nrc_cc` | |
| `ADS_MIN_DAILY_BUDGET` / `ADS_MAX_DAILY_BUDGET` / `ADS_MAX_LIFETIME_BUDGET` | 500 / 50,000 / 500,000 | cents |
| `ADS_MAX_RUN_DAYS` | 92 | |
| `ADS_IN_FLIGHT_GRACE_SECONDS` | 120 | wait before reconcile |
| `ADS_SWEEP_INTERVAL_SECONDS` | 300 | worker auto-pause |

## Demo testing: ADS_MODE=simulator

The whole run (checks, approval guard, cap, the two-person activate) is real; only the Marketing
API calls are simulated, and runs say `simulated: true`. It accepts posts the publishing
simulator made, so a demo can go from post to ad with nothing reaching Meta or spending.

- Only with `APP_ENV=local` or `demo` (settings refuse it elsewhere). Facebook Page posts only, as
  in live.
- Without Meta no ad account can be bound, so bind a labelled one to the demo's social set:
  `uv run python -m scripts.seed_simulated_ad_account --tenant-id <tenant> --social-set-id <set>
  --by <operator>` (database owner, the API's `TOKEN_ENCRYPTION_KEY`). It is named `<name>
  (SIMULATED)`, ACTIVE, in USD unless `--currency` says otherwise (match the study's ad settings),
  and is refused on a set that already has another ad account.
- The simulator keeps campaigns in the API process's memory: run one API replica for the demo,
  and don't restart it. The worker's auto-pause does nothing in this mode.
- The seed script refuses while `AD_SPEND_SYNC_ENABLED=true`, and nothing is written: the sync
  (scheduled and manual) always asks the real Meta and would call it with the simulated account.
  Keep it off while the account is bound.

## Simulated, pending

- Tests use a fake Marketing API; nothing touches the network.
- **Needs NRC's real account (staging, then 15 Dec):** a post published by an app in development
  mode cannot be advertised (Meta error 1885183), so the app must be live, or the post made by a
  live app. Check on the sandbox that name filtering works on each edge and that
  `OUTCOME_ENGAGEMENT` with `POST_ENGAGEMENT` is accepted. Sandbox accounts do not deliver.
- **Access**: Standard (now "Limited") access is enough for our own ad accounts; Advanced needs App
  Review (NRC-51).
- **Deploy (Prabhu):** `ADS_MODE=live`, `ADS_SITE_PRESETS`, `ADS_APPLY_HOSTS`. Then an admin sets
  each study's monthly cap (and the IRB number where the study has one). Staging's
  `ADS_APPLY_HOSTS` is `www.nrcinc.com`, where NRC's study and apply pages live.
- **Link ads, to check on the sandbox (NRC-63):** a creative with `link_data.picture` set to the
  signed S3 URL is accepted and shows the approved image; `APPLY_NOW` with `OUTCOME_TRAFFIC`;
  `url_tags` reach the apply page as `nrc_cc`. If Meta refuses `picture`, switch to uploading the
  image to `act_<id>/adimages` and sending `image_hash`.
- **NRC to confirm:** the Apply to Study host for `ADS_APPLY_HOSTS`, and the 16 eClinPro stage
  names for `STAGE_GROUPS` (asked of Prabhu, 10 Dec).
- **Pending elsewhere:** the web (apply page field on the study's ad settings, results on the ad
  screen), spend reporting (NRC-54).
- **Needs NRC (NRC-53):** coordinates for the four site presets, with labels equal to the study's
  site names; confirmation that health recruitment ads run with no special ad category; and
  Vishnu's answer on third-person copy and on the interest deny list.
- **Sandbox check (NRC-53):** read each created ad set back from Graph and compare
  `targeting.age_min/age_max`, `geo_locations.custom_locations[0]` (latitude, longitude, radius,
  unit), `targeting_automation.advantage_audience == 0`, no `interests`, and the campaign's
  `special_ad_categories == []`; confirm the sandbox accepts a 1-mile and a 15-mile radius.

## Alerts

Defined in `deploy/monitoring/alerts.yaml`; each log line carries the run id.

- `AdRunOutcomeUnknown` (`ad run outcome unknown run=... code=...`): open the run, wait
  `ADS_IN_FLIGHT_GRACE_SECONDS`, then `POST /ad-runs/{id}/reconcile`. Never retry or activate
  by hand first; reconcile reads Meta and never resends.
- `AdPauseUnconfirmed` (the same line with `code=PAUSE_UNCONFIRMED`): the campaign may still
  spend. Reconcile now; if it stays ACTIVE or UNKNOWN, pause the campaign in Ads Manager and
  reconcile again so the run shows PAUSED.
- `AdPauseRefused` (`auto-pause failed run=... code=...` or `re-pause after an overtaken
  activation unconfirmed run=...`): Meta refused the pause (the run keeps its state with a
  `state_code` such as `META_REFUSED`, `META_RATE_LIMITED` or `META_TOKEN_INVALID`). The sweep
  tries again every `ADS_SWEEP_INTERVAL_SECONDS`, but pause the campaign in Ads Manager now,
  then fix the cause (reconnect the ad account for a token error) and reconcile.

## Rollback

NRC-54's recruitment results migration `5c2f8e1a9d34` downgrades to `301954e06776` (analytics
exports) and drops its three tables (imported totals, revisions and the import audit); the
figures read `NOT_REPORTED` until NRC's files are imported again.

NRC-63's migration `b7e3c91d4a52` downgrades to `057e0b4c6512` and drops `study_ad_settings.apply_url`
and the link-ad columns on `ad_runs`; existing link ads keep running on Meta as created.

Set `ADS_MODE=off` (commands answer 501; the worker stops sweeping). Before that, press the
emergency stop so every campaign is paused on Meta. The migration `cffa90ce0c04` downgrades to
`7f19e5eae716` (NRC-54) and drops the four tables and the function; the ads stay paused on Meta
and can be deleted in Ads Manager. The worker keeps `SELECT` on `social_set_ad_accounts`, which
NRC-54's migration owns. NRC-65's `057e0b4c6512` (IRB number optional) sits under NRC-63's; rolling it
back writes `IRB-NOT-SET` into settings rows that have no IRB number, then restores NOT NULL.
