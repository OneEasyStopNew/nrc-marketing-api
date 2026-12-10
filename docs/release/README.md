# Release readiness (NRC-28)

One report per build: `scripts.release_report` gathers the test results, eval outputs, failure
drills, provider modes, pinned versions and sign-offs for one git commit and API image digest, and
says **Release ready: YES** or **NO**. It runs offline: no database, no provider calls, and it
never reads `.env` or any secret (only setting names, modes, model ids and versions from the chart
values).

## Producing the report

1. Take the build from the deploy run: the git commit (full 40-character sha) and the API image
   digest (`sha256:...`, the "Record the commit and image digests" step of Deploy staging).
2. Collect the inputs for that commit:
   - test results: `uv run pytest --junit-xml=unit.xml` (one file per suite; the file name is the
     suite name in the report),
   - evals, all three required: `scripts.eval_retrieval --json-out retrieval.json`,
     `scripts.eval_judge --out-json judge.json`, `scripts.eval_image --out-json image.json`,
   - failure drills, required: a `drills.json` (format below).
3. Run:

   ```bash
   uv run python -m scripts.release_report \
     --commit 4d1d0c9a3a09f8ef6627392815e115419cb660dc \
     --image-digest sha256:<64 hex> --environment staging \
     --junit unit.xml --eval-retrieval retrieval.json --eval-judge judge.json \
     --eval-image image.json --drills drills.json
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
- missing evidence: no `--drills`, a drills file that lists none, or a retrieval, judge or image
  eval not given (or an output with no model in it),
- a failed drill, or a drill whose `build` or `environment` is not the report's,
- a JUnit file that records a `commit`, `image_digest` or `environment` other than the report's,
- a policy bundle whose approval is not APPROVED,
- no chart values for the environment, `APP_ENV` in them not matching it, a provider in
  simulator mode, or a model id outside the list pinned in the code.

Evals without a pass mark (judge, image), developer-labelled eval cases and inputs that record no
build are listed as open items for the signers.

### Build and environment of each input

| Input | Records build and environment? | Checked |
|---|---|---|
| Drills file | Yes: `build` (commit and image digest) and `environment` are required on each drill | Must match the report, else a blocker |
| JUnit XML | Can: `<testsuite>` properties `commit`, `image_digest`, `environment` (pytest `record_testsuite_property`) | Each one present must match; a file with none is an open item |
| Eval outputs (retrieval, judge, image) | No: the eval scripts write no build or environment | Not checked; an open item asks the signers to confirm the run |
| Sign-offs | Build yes, environment no | Build must match, else exit 2 |

A drill's environment must be the report's, so a production report needs drills run on
production.

### Real or simulated

Each run is labelled. Provider modes come from `deploy/helm/nrc-marketing-api/values-<environment>.yaml`
over `values.yaml` and the settings defaults: `live` is real, `simulator` is simulated, `off` is
off. An eval whose model id starts with `simulator:` is simulated. Unit and integration suites are
always labelled simulated: they run against fakes and simulators. Drills state their own.

### Drills file

```json
{
  "drills": [
    {
      "name": "provider-outage",
      "outcome": "PASSED",
      "run_on": "2026-12-15",
      "build": {
        "commit": "<the report's 40-character commit>",
        "image_digest": "sha256:<the report's image digest>"
      },
      "environment": "staging",
      "provider_mode": "real",
      "evidence": "https://...",
      "note": "docs/runbooks/provider-outage.md, Bedrock throttled for 10 minutes"
    }
  ]
}
```

`outcome` is PASSED or FAILED, `build` the deployment the drill ran against, `environment`
staging or production, `provider_mode` real or simulated, `evidence` an https link. A drill without
`build` is an invalid input (exit 2).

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
