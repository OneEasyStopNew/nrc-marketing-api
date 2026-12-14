# Release readiness (NRC-28)

One report per build: `scripts.release_report` gathers the test results, eval outputs, failure
drills, provider modes, pinned versions and sign-offs for one git commit and API image digest, and
says **Release ready: YES** or **NO**. It runs offline: no database, no provider calls, and it
never reads `.env` or any secret (only setting names, modes, model ids and versions from the chart
values).

## Producing the report

1. Take the build from the deploy run: the git commit (full 40-character sha) and the API image
   digest (`sha256:...`, the "Record the commit and image digests" step of Deploy staging).
2. Collect the inputs for that build. Each one must record its provenance (below):
   - test results: `uv run pytest --junit-xml=unit.xml` (one file per suite; the file name is the
     suite name in the report),
   - evals, all three required: `scripts.eval_retrieval --json-out retrieval.json`,
     `scripts.eval_judge --out-json judge.json`, `scripts.eval_image --out-json image.json`,
     plus an `evals.json` that gives each output's provenance,
   - failure drills, required: a `drills.json`,
   - smoke checks, required for production: a `smoke.json` from the checks run right after the
     deploy.
3. Run:

   ```bash
   uv run python -m scripts.release_report \
     --commit 4d1d0c9a3a09f8ef6627392815e115419cb660dc \
     --image-digest sha256:9f2c4e7a1b3d5f6e8a0c2e4b6d8f1a3c5e7b9d1f3a5c7e9b2d4f6a8c0e2b4d6f \
     --environment production \
     --junit unit.xml --eval-retrieval retrieval.json --eval-judge judge.json \
     --eval-image image.json --eval-provenance evals.json \
     --drills drills.json --smoke-checks smoke.json --require-ready
   ```

   It writes `release-reports/release-<environment>-<commit 12>-<digest 12>.md` and `.json`
   (git-ignored; attach both to the release). `--require-ready` makes it exit 1 when the release
   is not ready, for use in a pipeline.

Exit status: 0 report written, 1 not ready (only with `--require-ready`), 2 an input is invalid or
a sign-off record is inconsistent (nothing is written).

### What "not ready" means

The report lists blockers. Any one of them makes it **Release ready: NO**:

- a sign-off that is not APPROVED (PENDING or REJECTED),
- no test results, or a suite with a failure or error (an empty suite counts as failed),
- the retrieval eval below its threshold (mandatory-rule coverage 100%, the one pass mark an eval
  script defines),
- missing evidence: no `--drills`, a drills file that lists none, a retrieval, judge or image
  eval not given (or an output with no model in it), or, for production, no `--smoke-checks`,
- a failed drill or smoke check,
- any test suite, eval output, drill or smoke check whose provenance is missing, partial or
  doesn't match the report (next section),
- a policy bundle whose approval is not APPROVED,
- no chart values for the environment, `APP_ENV` in them not matching it, a provider in
  simulator mode, or a model id outside the list pinned in the code.

Evals without a pass mark (judge, image) and developer-labelled eval cases are listed as open
items for the signers.

### Provenance: which build and environment each input came from

Every piece of evidence records three values, and all three are required:

| Field | Must be |
|---|---|
| `commit` | the report's commit |
| `image_digest` | the report's image digest |
| `source_environment` | where the evidence was produced: the report's environment; for JUnit suites also `ci`; for drills see the exception below |

No provenance, a missing field, or a value for another build or environment is a blocker that
names the input and the field, so `--require-ready` fails. Where each input carries it:

| Input | Where the provenance is |
|---|---|
| JUnit XML | `<testsuite>` properties `commit`, `image_digest`, `source_environment` (pytest `record_testsuite_property`). `source_environment` is `ci` when the suite ran in CI against the build, or the report's environment; any other environment (a staging suite on a production report) is a blocker. Commit and digest must still match. A file with none of them is a blocker; two different values for one property is an invalid input (exit 2) |
| Eval outputs | `evals.json`: one entry per output with `output_sha256` (the `sha256sum` of that exact file) and `provenance`. The eval scripts' own output has no room for it, so the hash ties the entry to the file |
| Drills | `provenance` on each drill |
| Smoke checks | `provenance` on each check |
| Sign-offs | `build` on each decision (no environment); another build stops the script (exit 2) |

The exception: a destructive drill (outage, failover, restore) need not be broken on production.
Its staging run counts for a production report when it is the same build (commit and image
digest match), it says `"destructive": true`, and it has a `staging_approval`. The report shows
the source as "staging, standing in for production" with who approved it. Without the approval,
a non-destructive drill, or a different digest, it is a blocker.

Smoke checks are their own evidence type, not a drill or an eval. A production report needs
them, from production. A staging report checks them when given.

### Real or simulated

Each run is labelled. Provider modes come from `deploy/helm/nrc-marketing-api/values-<environment>.yaml`
over `values.yaml` and the settings defaults: `live` is real, `simulator` is simulated, `off` is
off. An eval whose model id starts with `simulator:` is simulated. Unit and integration suites are
always labelled simulated: they run against fakes and simulators. Drills state their own.

### Example evidence files

Values here are made up for the example. `evals.json`:

```json
{
  "evals": [
    {
      "eval": "retrieval",
      "output_sha256": "5be1c0d27a8f4e3b9c6d2a1f0e7b8c9d4a3f2e1d0c9b8a7f6e5d4c3b2a1f0e9d",
      "provenance": {
        "commit": "4d1d0c9a3a09f8ef6627392815e115419cb660dc",
        "image_digest": "sha256:9f2c4e7a1b3d5f6e8a0c2e4b6d8f1a3c5e7b9d1f3a5c7e9b2d4f6a8c0e2b4d6f",
        "source_environment": "production"
      }
    }
  ]
}
```

(with one entry each for `judge` and `image` too). `drills.json`, a restore drill run on staging
for a production report:

```json
{
  "drills": [
    {
      "name": "database-restore",
      "outcome": "PASSED",
      "run_on": "2026-12-14",
      "provenance": {
        "commit": "4d1d0c9a3a09f8ef6627392815e115419cb660dc",
        "image_digest": "sha256:9f2c4e7a1b3d5f6e8a0c2e4b6d8f1a3c5e7b9d1f3a5c7e9b2d4f6a8c0e2b4d6f",
        "source_environment": "staging"
      },
      "destructive": true,
      "staging_approval": {
        "approved_by": "Prabhu",
        "approved_on": "2026-12-13",
        "evidence": "https://github.com/OneEasyStopNew/nrc-marketing-api/actions/runs/12938466021"
      },
      "provider_mode": "real",
      "evidence": "https://github.com/OneEasyStopNew/nrc-marketing-api/actions/runs/12938475610",
      "note": "docs/runbooks/backup-restore.md, restored the 02:00 snapshot in 14 minutes"
    }
  ]
}
```

`outcome` is PASSED or FAILED, `provider_mode` real or simulated, `evidence` an https link. A
non-destructive drill for production carries `"source_environment": "production"` and no
`staging_approval`. `smoke.json`:

```json
{
  "smoke_checks": [
    {
      "name": "health-and-sign-in",
      "outcome": "PASSED",
      "run_on": "2026-12-15",
      "provenance": {
        "commit": "4d1d0c9a3a09f8ef6627392815e115419cb660dc",
        "image_digest": "sha256:9f2c4e7a1b3d5f6e8a0c2e4b6d8f1a3c5e7b9d1f3a5c7e9b2d4f6a8c0e2b4d6f",
        "source_environment": "production"
      },
      "evidence": "https://github.com/OneEasyStopNew/nrc-marketing-api/actions/runs/12938501244",
      "note": "/health 200, Cognito sign-in, one study list read"
    }
  ]
}
```

In JUnit XML (pytest `record_testsuite_property` in a session fixture):

```xml
<testsuite name="pytest" tests="812">
  <properties>
    <property name="commit" value="4d1d0c9a3a09f8ef6627392815e115419cb660dc"/>
    <property name="image_digest" value="sha256:9f2c4e7a1b3d5f6e8a0c2e4b6d8f1a3c5e7b9d1f3a5c7e9b2d4f6a8c0e2b4d6f"/>
    <property name="source_environment" value="ci"/>
  </properties>
  ...
</testsuite>
```

## Recording a sign-off

Sign-offs live in [`signoffs.json`](signoffs.json), one record per role. A record stays PENDING
until it is really signed. To sign, the signer opens (or approves) a PR that changes only their
own record:

```json
{
  "role": "product",
  "signer": "Vishnu",
  "signer_confirmed": true,
  "decision": "APPROVED",
  "decision_date": "2026-12-15",
  "build": {
    "commit": "<the report's 40-character commit>",
    "image_digest": "sha256:<the report's image digest>"
  },
  "evidence": "https://<link to the release report or the evidence reviewed>",
  "evidence_from": [],
  "note": ""
}
```

APPROVED or REJECTED needs all of: a confirmed signer, the decision date (not in the future), the
build and an evidence link (https). The build must be the report's build: a sign-off for another
build stops the script. A new build needs new sign-offs. Someone who supplies evidence is listed
in `evidence_from`; that is not a signature.

## Signers (Vishnu's decision, 10 Dec 2026)

| Role | Signer | Status |
|---|---|---|
| Product | Vishnu | PENDING until he signs a build |
| Ops | Prabhu | PENDING his confirmation as signer |
| Policy | to be confirmed (independent) | PENDING; Firoz can provide evidence, which is not a signature |
| Security | to be confirmed (independent) | PENDING |
