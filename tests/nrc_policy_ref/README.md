# nrc_policy_ref — reference contract for NRC-4 / NRC-5

Vendored from `nrc_policy_ref-v0.3.zip` (the policy deliverable), then updated here to the v1.0 bundle
(`scripts/data/nrc-ipb-bundle-v1.0.json`, a byte-identical copy of the development-owned bundle) and
run by this repo's pytest. Changes from the delivered copy: the bundle is read from `scripts/data`,
imports use `tests.nrc_policy_ref`, files are read as UTF-8, the code is reformatted by ruff, and the
contract and fixtures follow the v1.0 shape. The bundle builder and PDF scripts stay with the policy
deliverable. `scripts/import_policy_bundle.py` and `tests/test_policy_bundle_import.py` check the
runtime import against this contract (still on the v0.3 candidate file until the importer PR).

Reference implementation of the policy-bundle contract. Not production code; a spec the real loader and
validators must match.

- `bundle.schema.json` — JSON Schema for the bundle (`nrc.policy-bundle/0.2`, unchanged for v1.0).
- `contract.py` — `load_bundle` (schema, content sha256, quotation sha256, runtime activation guard),
  `check_vocabulary` (bundle 1.x only; an unknown predicate or input word is refused), `legacy_id_map`,
  `fold` and `phrase_hits` (accent-insensitive whole-word matching from `language_artifacts`),
  `select_rules` (structured predicates only, `evaluation_scope: once_per_snapshot`, `distribution`,
  `required_study_fact`, channel content rules CHV-01..03; semantic hits can add advisory rules, never
  remove mandatory ones), `evaluate` (deterministic checks for CTX-01, FED-01, FED-04, FED-11, FACT-01,
  FACT-02, CTRL-01, CTRL-02, CHV-01 and the channel rules, plus readiness aggregation), `build_graph`.
- `fixtures/labelled_fixtures.json` — 95 labelled cases: 83 from `make_fixtures.py` and the 12 Spanish
  posts of the bundle's `language_artifacts.fixtures`. Regenerate with
  `python -m tests.nrc_policy_ref.make_fixtures` from the repo root; never edit it by hand.
- `test_contract.py` — 148 tests.

Semantic judgments (model calls) are inputs, stubbed by labelled results: the tests prove the contract,
not model quality. The Spanish cases check the deterministic rules (FED-04, FED-11, FACT-01, FACT-02,
CTRL-01) and the selection; their semantic labels are fed to the contract as the judge's answer.

Values the bundle and schema pin as they are, listed so the importer PR can decide: `DRAFT`, `PENDING`,
`PROPOSED` and the `*_PROPOSED` provenance and mandatory-decision values (schema enums), and
`PROVISIONAL_GATED` (TikTok paid status, asserted by `test_tiktok_provisional`). The suite itself now
emits `APPLIED_VIA_NRC_BASELINE`.

Run from the repo root (the repo's conftest needs the usual test settings):

    uv run pytest tests/nrc_policy_ref -q
