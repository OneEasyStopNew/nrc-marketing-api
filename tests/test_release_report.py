# The release readiness report (NRC-28) from fixture inputs: readiness, real or simulated labels,
# sign-off checks, evidence provenance and secret hygiene. Offline: eval outputs are written with
# the eval scripts' own report types, so a change to their shape breaks these tests.

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import pytest

from app.core.config import Settings
from app.models.enums import RetrievalMode
from scripts import eval_image, eval_judge, eval_retrieval, release_report
from scripts.release_report import Build, Environment, EvalKind, Inputs, ReportInputError, RunLabel

COMMIT: Final = "4d1d0c9a3a09f8ef6627392815e115419cb660dc"
DIGEST: Final = "sha256:" + "ab" * 32
OTHER_COMMIT: Final = "0" * 40
OTHER_DIGEST: Final = "sha256:" + "cd" * 32
BUILD: Final = Build(commit=COMMIT, image_digest=DIGEST)
NOW: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
EVIDENCE: Final = "https://github.com/OneEasyStopNew/nrc-marketing-api/actions/runs/1"
# A made-up value standing in for a secret: it must never reach the report.
FAKE_SECRET: Final = "fake-secret-7c1e9b"  # noqa: S105  # a marker, not a credential
PASSING_JUNIT: Final = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="3">
<testcase classname="tests.test_a" name="test_one"/>
<testcase classname="tests.test_a" name="test_two"/>
<testcase classname="tests.test_a" name="test_three"><skipped message="no db"/></testcase>
</testsuite></testsuites>
"""
FAILING_JUNIT: Final = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="2">
<testcase classname="tests.test_b" name="test_ok"/>
<testcase classname="tests.test_b" name="test_broken"><failure message="boom">x</failure>
</testcase>
</testsuite></testsuites>
"""
STAGING_VALUES: Final = """env:
  APP_ENV: staging
  VALIDATION_MODEL_MODE: live
  BEDROCK_VALIDATION_MODEL_ID: mistral.mistral-large-3-675b-instruct
  IMAGE_VALIDATION_MODE: live
  BEDROCK_IMAGE_MODEL_ID: mistral.mistral-large-3-675b-instruct
  GENERATION_MODE: live
  HIGGSFIELD_MODEL: higgsfield-ai/soul/v2/standard
  PUBLISHING_MODE: live
  EMBEDDING_MODE: "off"
"""
PRODUCTION_VALUES: Final = STAGING_VALUES.replace("APP_ENV: staging", "APP_ENV: production")


def _signoff(role: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "role": role,
        "signer": role.title(),
        "signer_confirmed": True,
        "decision": "APPROVED",
        "decision_date": "2026-12-09",
        "build": {"commit": COMMIT, "image_digest": DIGEST},
        "evidence": EVIDENCE,
    }
    return record | (overrides or {})


def _signoff_file(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text(
        json.dumps({"_note": "test", "schema_version": 1, "signoffs": records}), encoding="utf-8"
    )
    return path


def _all_approved(tmp_path: Path, **changes: dict[str, Any]) -> Path:
    records = [
        _signoff(role, changes.get(role)) for role in ("product", "ops", "policy", "security")
    ]
    return _signoff_file(tmp_path / "signoffs.json", records)


def _chart(tmp_path: Path, staging: str = STAGING_VALUES, production: str | None = None) -> Path:
    chart = tmp_path / "chart"
    chart.mkdir(exist_ok=True)
    (chart / "values.yaml").write_text("env:\n  APP_ENV: staging\n", encoding="utf-8")
    (chart / "values-staging.yaml").write_text(staging, encoding="utf-8")
    if production is not None:
        (chart / "values-production.yaml").write_text(production, encoding="utf-8")
    return chart


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _retrieval_output(path: Path, *, found: int = 4, model: str | None = None) -> Path:
    ratio = eval_retrieval.Ratio(found=found, expected=4)
    group = eval_retrieval.Group(
        cases=2,
        reused=0,
        mandatory_coverage=ratio,
        evidence_recall=eval_retrieval.Ratio(found=3, expected=4),
        search_recall=eval_retrieval.Ratio(found=0, expected=0),
        latency_p50_ms=12.5,
        latency_p95_ms=20.0,
    )
    report = eval_retrieval.Report(
        labelled_by="developer (synthetic)",
        policy_bundle_id=UUID("7a1b2c3d-0000-4000-8000-000000000001"),
        policy_bundle_version=3,
        study_snapshot_id=UUID("7a1b2c3d-0000-4000-8000-000000000002"),
        retrieval_mode=RetrievalMode.LEXICAL_ONLY if model is None else RetrievalMode.FULL,
        embedding_model_id=model,
        top_k=5,
        overall=group,
        by_language={"en": group},
        by_rule={"REC-01": ratio},
        cost=eval_retrieval.CostEstimate(model, 10, 100, None, None),
    )
    return _write(path, eval_retrieval.report_json(report))


def _judge_output(path: Path, model_id: str = "mistral.mistral-large-3-675b-instruct") -> Path:
    report = eval_judge.ModelReport(
        model_id=model_id, calls=10, valid=9, violations=6, missed=1, false_flags=2
    )
    report.cost_usd = Decimal("0.0123")
    return _write(path, json.dumps([asdict(report)], indent=1, default=str))


def _image_output(path: Path) -> Path:
    report = eval_image.ModelReport(model_id="mistral.mistral-large-3-675b-instruct", calls=4)
    report.mandatory = eval_image.RuleCount(violations=3, caught=3)
    textract = {"img-01": {"latency_ms": 900, "words_read": 12}, "img-02": {"error": "Throttled"}}
    payload = {"textract": textract, "models": [asdict(report)]}
    return _write(path, json.dumps(payload, indent=1, default=str))


def _provenance(source: str = "staging", **changes: str | None) -> dict[str, str]:
    # The report's build from the given source; a None change drops that field.
    recorded = {"commit": COMMIT, "image_digest": DIGEST, "source_environment": source} | changes
    return {name: value for name, value in recorded.items() if value is not None}


def _drills(path: Path, outcome: str = "PASSED", **changes: Any) -> Path:
    drill = {
        "name": "provider-outage",
        "outcome": outcome,
        "run_on": "2026-12-08",
        "provenance": _provenance(),
        "provider_mode": "real",
        "evidence": EVIDENCE,
    } | changes
    return _write(path, json.dumps({"drills": [{k: v for k, v in drill.items() if v is not None}]}))


def _smoke_checks(path: Path, outcome: str = "PASSED", **changes: Any) -> Path:
    check = {
        "name": "health-and-sign-in",
        "outcome": outcome,
        "run_on": "2026-12-09",
        "provenance": _provenance(),
        "evidence": EVIDENCE,
    } | changes
    payload = {"smoke_checks": [{k: v for k, v in check.items() if v is not None}]}
    return _write(path, json.dumps(payload))


def _eval_provenance(
    path: Path,
    outputs: Mapping[EvalKind, Path | None],
    source: str = "staging",
    **changes: dict[str, Any] | None,
) -> Path:
    # One entry per eval output given, bound to its file by sha256; changes[kind] replaces
    # fields of that entry, and None leaves the eval out.
    entries = []
    for kind, output in outputs.items():
        change = changes.get(kind.value, {})
        if output is None or change is None:
            continue
        entry = {
            "eval": kind.value,
            "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "provenance": _provenance(source),
        }
        entries.append({k: v for k, v in (entry | change).items() if v is not None})
    return _write(path, json.dumps({"evals": entries}))


def _bundle(path: Path, approval: str = "APPROVED") -> Path:
    # The committed bundle document with its approval status set.
    document = json.loads(release_report.DEFAULT_POLICY_BUNDLE.read_text(encoding="utf-8"))
    document["bundle"]["approval"]["status"] = approval
    return _write(path, json.dumps(document))


def _junit(
    path: Path, text: str = PASSING_JUNIT, source: str = "staging", **changes: str | None
) -> Path:
    # pytest's record_testsuite_property output: <properties> on the first <testsuite>, the
    # report's build from the source by default; a None change drops that property.
    path.parent.mkdir(exist_ok=True)
    props = "".join(
        f'<property name="{k}" value="{v}"/>' for k, v in _provenance(source, **changes).items()
    )
    return _write(
        path, text.replace('">\n<testcase', f'"><properties>{props}</properties>\n<testcase', 1)
    )


def _inputs(
    tmp_path: Path, environment: Environment = Environment.STAGING, **overrides: Any
) -> Inputs:
    # Defaults are written only for what the test doesn't override, in their own folder, with
    # provenance for the report's build from the report's environment.
    base = tmp_path / "defaults"
    base.mkdir(exist_ok=True)
    source = environment.value
    defaults: dict[str, Callable[[], Any]] = {
        "signoffs": lambda: _all_approved(base),
        "junit": lambda: (_junit(base / "unit.xml", source=source),),
        "eval_retrieval": lambda: _retrieval_output(base / "retrieval.json"),
        "eval_judge": lambda: _judge_output(base / "judge.json"),
        "eval_image": lambda: _image_output(base / "image.json"),
        "drills": lambda: _drills(base / "drills.json", provenance=_provenance(source)),
        "smoke_checks": lambda: _smoke_checks(base / "smoke.json", provenance=_provenance(source)),
        "chart": lambda: _chart(base, production=PRODUCTION_VALUES),
        "policy_bundle": lambda: _bundle(base / "bundle.json"),
    }
    values = {key: make() for key, make in defaults.items() if key not in overrides}
    chosen = values | overrides
    if "eval_provenance" not in overrides:
        outputs = {
            EvalKind.RETRIEVAL: chosen["eval_retrieval"],
            EvalKind.JUDGE: chosen["eval_judge"],
            EvalKind.IMAGE: chosen["eval_image"],
        }
        chosen["eval_provenance"] = _eval_provenance(base / "evals.json", outputs, source)
    fixed: dict[str, Any] = {"build": BUILD, "environment": environment}
    return Inputs(**(fixed | chosen))


def test_report_from_fixture_inputs_is_ready_and_named_by_build(tmp_path: Path) -> None:
    report = release_report.build_report(_inputs(tmp_path), NOW)

    assert report.ready, report.blockers
    assert report.blockers == ()
    (suite,) = report.suites
    assert (suite.name, suite.tests, suite.passed, suite.failed, suite.skipped) == (
        "unit",
        3,
        2,
        0,
        1,
    )
    retrieval = report.evals[0]
    assert retrieval.outcome == release_report.Outcome.PASSED
    assert retrieval.threshold == release_report.RETRIEVAL_THRESHOLD
    assert retrieval.metrics["mandatory-rule coverage"] == "100% (4/4)"
    assert retrieval.metrics["policy bundle"].endswith(" v3")
    judge = report.evals[1]
    assert judge.metrics["missed mandatory violations"] == "1 of 6"
    assert judge.threshold is None
    assert [run.label for run in report.evals] == [RunLabel.REAL] * 4
    assert report.policy_bundle.bundle_version == "0.3.0"
    pinned = {item.setting: item for item in report.deployment.pinned}
    assert pinned["BEDROCK_VALIDATION_MODEL_ID"].pinned is True
    # Unset in the values: the settings default.
    assert pinned["META_GRAPH_VERSION"].value == Settings.model_fields["meta_graph_version"].default

    markdown_path, json_path = release_report.write_report(report, tmp_path / "out")
    assert markdown_path.name == f"release-staging-{COMMIT[:12]}-{'ab' * 6}.md"
    assert json_path.stem == markdown_path.stem
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "**Release ready: YES**" in markdown
    assert f"`{DIGEST}`" in markdown
    assert "\r\n" not in markdown_path.read_bytes().decode("utf-8")
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["schema"] == release_report.REPORT_SCHEMA
    assert data["build"] == {"commit": COMMIT, "image_digest": DIGEST}
    assert data["ready"] is True
    assert data["signoffs"][0]["decision"] == "APPROVED"


def test_absent_evals_and_drills_show_not_run(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, eval_retrieval=None, eval_judge=None, eval_image=None, drills=None)

    report = release_report.build_report(inputs, NOW)
    markdown = release_report.report_markdown(report)

    assert all(run.outcome == release_report.Outcome.NOT_RUN for run in report.evals)
    assert report.drills is None
    assert "## Failure drills\n\nNot run." in markdown
    assert not report.ready
    assert report.blockers == (
        "Policy retrieval (scripts.eval_retrieval): not run",
        "Text judge (scripts.eval_judge): not run",
        "Image validation (scripts.eval_image): not run",
        "failure drills: not run (run them, then pass --drills)",
    )


def test_simulated_providers_and_runs_are_labelled_simulated(tmp_path: Path) -> None:
    values = STAGING_VALUES.replace("PUBLISHING_MODE: live", "PUBLISHING_MODE: simulator").replace(
        "IMAGE_VALIDATION_MODE: live", "IMAGE_VALIDATION_MODE: simulator"
    )
    inputs = _inputs(
        tmp_path,
        chart=_chart(tmp_path, values),
        eval_retrieval=_retrieval_output(tmp_path / "r.json", model="simulator:token-hash-v1"),
        eval_judge=_judge_output(tmp_path / "j.json", model_id="simulator:judge-v1"),
    )

    report = release_report.build_report(inputs, NOW)

    modes = {mode.setting: mode.label for mode in report.deployment.providers}
    assert modes["PUBLISHING_MODE"] == RunLabel.SIMULATED
    assert modes["IMAGE_VALIDATION_MODE"] == RunLabel.SIMULATED
    assert modes["VALIDATION_MODEL_MODE"] == RunLabel.REAL
    assert modes["EMBEDDING_MODE"] == RunLabel.OFF
    assert report.evals[0].label == RunLabel.SIMULATED
    assert report.evals[1].label == RunLabel.SIMULATED
    # Unit tests run against fakes and simulators.
    assert report.suites[0].label == RunLabel.SIMULATED
    assert not report.ready
    assert "PUBLISHING_MODE=simulator is not allowed in staging" in report.blockers
    assert "| PUBLISHING_MODE | Publishing (Meta and other channels) | simulator | simulated |" in (
        release_report.report_markdown(report)
    )


def test_committed_signoffs_are_pending_so_the_release_is_not_ready(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, signoffs=release_report.DEFAULT_SIGNOFFS)

    report = release_report.build_report(inputs, NOW)

    signers = {record.role: (record.signer, record.decision) for record in report.signoffs}
    assert signers == {
        "product": ("Vishnu", "PENDING"),
        "ops": ("Prabhu", "PENDING"),
        "policy": (None, "PENDING"),
        "security": (None, "PENDING"),
    }
    assert not report.ready
    assert "policy sign-off is PENDING" in report.blockers
    markdown = release_report.report_markdown(report)
    assert "**Release ready: NO**" in markdown
    assert "| ops | Prabhu (to confirm) | PENDING |" in markdown
    assert "Evidence from: Firoz." in markdown


@pytest.mark.parametrize(
    "changes",
    [
        {"decision": "PENDING"},
        {"decision": "REJECTED"},
    ],
)
def test_one_unapproved_signoff_keeps_the_release_not_ready(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    signoffs = _all_approved(tmp_path, security=changes)

    report = release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW)

    assert not report.ready
    assert report.blockers == (f"security sign-off is {changes['decision']}",)


def test_failed_suite_or_retrieval_threshold_makes_the_release_not_ready(tmp_path: Path) -> None:
    inputs = _inputs(
        tmp_path,
        junit=(
            _junit(tmp_path / "unit.xml"),
            _junit(tmp_path / "integration.xml", FAILING_JUNIT),
        ),
        eval_retrieval=_retrieval_output(tmp_path / "r.json", found=3),
    )

    report = release_report.build_report(inputs, NOW)

    assert not report.ready
    assert report.blockers == (
        "suite integration failed (1 failed, 0 errors, 2 tests)",
        "Policy retrieval (scripts.eval_retrieval) below its threshold "
        "(mandatory-rule coverage = 100%)",
    )
    assert report.suites[1].failing == ("tests.test_b::test_broken",)


def test_no_test_results_or_failed_drill_makes_the_release_not_ready(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, junit=(), drills=_drills(tmp_path / "d.json", "FAILED"))

    report = release_report.build_report(inputs, NOW)

    assert report.blockers == (
        "no test results (pass --junit)",
        "drill provider-outage failed",
    )


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"evidence": None}, "security APPROVED without an evidence link"),
        ({"signer": None}, "security APPROVED without a signer"),
        ({"decision_date": None}, "security APPROVED without a decision date"),
        ({"build": None}, "security APPROVED without a build"),
        ({"decision": "REJECTED", "evidence": None}, "security REJECTED without an evidence link"),
        (
            {"signer_confirmed": False},
            "security APPROVED by Security, who is not a confirmed signer",
        ),
        ({"decision_date": "2026-12-11"}, "security APPROVED dated in the future (2026-12-11)"),
        ({"role": "legal"}, "unknown role 'legal'"),
        ({"role": "ops"}, "role 'ops' is listed twice"),
    ],
)
def test_inconsistent_signoffs_are_rejected(
    tmp_path: Path, changes: dict[str, Any], problem: str
) -> None:
    signoffs = _all_approved(tmp_path, security=changes)

    with pytest.raises(ReportInputError) as raised:
        release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW)

    assert problem in raised.value.problems


def test_missing_role_and_bad_evidence_link_are_rejected(tmp_path: Path) -> None:
    missing = _signoff_file(tmp_path / "missing.json", [_signoff("product"), _signoff("ops")])
    with pytest.raises(ReportInputError) as raised:
        release_report.build_report(_inputs(tmp_path, signoffs=missing), NOW)
    assert raised.value.problems == ("role 'policy' has no record", "role 'security' has no record")

    plain_http = _all_approved(tmp_path, ops={"evidence": "http://example.com/run"})
    with pytest.raises(ReportInputError, match="evidence must be an https link"):
        release_report.build_report(_inputs(tmp_path, signoffs=plain_http), NOW)


@pytest.mark.parametrize(
    "build",
    [
        {"commit": "0" * 40, "image_digest": DIGEST},
        {"commit": COMMIT, "image_digest": "sha256:" + "cd" * 32},
    ],
)
def test_signoff_for_another_build_is_rejected(tmp_path: Path, build: dict[str, str]) -> None:
    signoffs = _all_approved(tmp_path, product={"build": build})

    with pytest.raises(ReportInputError) as raised:
        release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW)

    (problem,) = raised.value.problems
    assert problem.startswith("product APPROVED build mismatch: signed ")
    assert problem.endswith(f"report is for {BUILD.name}")


def test_pending_signoff_may_name_another_build(tmp_path: Path) -> None:
    other = {"commit": "0" * 40, "image_digest": DIGEST}
    signoffs = _all_approved(tmp_path, ops={"decision": "PENDING", "build": other})

    report = release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW)

    assert report.blockers == ("ops sign-off is PENDING",)


def test_main_exits_non_zero_on_an_inconsistent_signoff_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _inputs(tmp_path, signoffs=_all_approved(tmp_path, ops={"evidence": None}))
    out_dir = tmp_path / "out"

    status = release_report.main([*_argv(inputs), "--out-dir", str(out_dir)])

    assert status == release_report.EXIT_INVALID
    assert not out_dir.exists()
    assert "ops APPROVED without an evidence link" in capsys.readouterr().out


def test_main_writes_the_report_and_require_ready_fails_when_not_ready(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, signoffs=release_report.DEFAULT_SIGNOFFS)
    out_dir = tmp_path / "out"

    assert release_report.main([*_argv(inputs), "--out-dir", str(out_dir)]) == 0
    status = release_report.main([*_argv(inputs), "--out-dir", str(out_dir), "--require-ready"])

    assert status == release_report.EXIT_NOT_READY
    assert sorted(path.suffix for path in out_dir.iterdir()) == [".json", ".md"]


def test_main_rejects_a_short_commit(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["--commit", COMMIT[:7], "--image-digest", DIGEST, "--environment", "staging"]

    assert release_report.main(argv) == release_report.EXIT_INVALID
    assert "commit must be a full 40-character" in capsys.readouterr().out


def test_production_without_chart_values_is_not_ready(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, Environment.PRODUCTION, chart=_chart(tmp_path))

    report = release_report.build_report(inputs, NOW)

    assert report.deployment.values_file is None
    assert "no chart values for production (values-production.yaml)" in report.blockers


def test_real_staging_chart_is_read_as_live(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path, chart=release_report.DEFAULT_CHART)

    report = release_report.build_report(inputs, NOW)

    modes = {mode.setting: mode.value for mode in report.deployment.providers}
    assert modes["VALIDATION_MODEL_MODE"] == "live"
    # Embeddings are on for staging: the active rulebook has an index (see values-staging.yaml).
    assert modes["EMBEDDING_MODE"] == "live"
    assert report.deployment.app_env == "staging"
    assert all(item.pinned is not False for item in report.deployment.pinned)
    # Staging runs ads live (#91), so nothing blocks it
    assert modes["ADS_MODE"] == "live"
    assert report.blockers == ()


def test_junit_with_a_dtd_is_refused(tmp_path: Path) -> None:
    xml = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><testsuites/>'

    with pytest.raises(ReportInputError, match="DTDs and entities are not accepted"):
        release_report.parse_junit(_write(tmp_path / "evil.xml", xml))


def test_no_secret_values_reach_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Secrets in the environment, the chart values and captured test output stay out, and the
    # settings are never loaded (that would read .env).
    monkeypatch.setenv("META_APP_SECRET", FAKE_SECRET)
    monkeypatch.setenv("HIGGSFIELD_API_KEY", FAKE_SECRET)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the report must not load the settings")

    monkeypatch.setattr(Settings, "__init__", refuse)
    values = STAGING_VALUES + f'  META_APP_SECRET: "{FAKE_SECRET}"\n  DATABASE_URL: {FAKE_SECRET}\n'
    junit = PASSING_JUNIT.replace(
        '<testcase classname="tests.test_a" name="test_two"/>',
        '<testcase classname="tests.test_a" name="test_two">'
        f"<system-out>token={FAKE_SECRET}</system-out></testcase>",
    ).replace("<skipped message", f"<failure message='{FAKE_SECRET}'/><skipped message")
    inputs = _inputs(
        tmp_path, chart=_chart(tmp_path, values), junit=(_write(tmp_path / "u.xml", junit),)
    )

    report = release_report.build_report(inputs, NOW)
    markdown_path, json_path = release_report.write_report(report, tmp_path / "out")

    assert report.suites[0].failed == 1
    for path in (markdown_path, json_path):
        text = path.read_text(encoding="utf-8")
        assert FAKE_SECRET not in text
        assert "META_APP_SECRET" not in text
        assert "DATABASE_URL" not in text


def test_signoff_errors_do_not_echo_input_values(tmp_path: Path) -> None:
    signoffs = _all_approved(tmp_path, ops={"surprise": FAKE_SECRET})

    with pytest.raises(ReportInputError) as raised:
        release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW)

    assert FAKE_SECRET not in str(raised.value)
    assert "signoffs.1.surprise: Extra inputs are not permitted" in str(raised.value)


def _argv(inputs: Inputs) -> list[str]:
    argv = [
        "--commit",
        inputs.build.commit,
        "--image-digest",
        inputs.build.image_digest,
        "--environment",
        inputs.environment.value,
        "--signoffs",
        str(inputs.signoffs),
        "--chart",
        str(inputs.chart),
        "--policy-bundle",
        str(inputs.policy_bundle),
    ]
    for junit in inputs.junit:
        argv += ["--junit", str(junit)]
    for flag, path in (
        ("--eval-retrieval", inputs.eval_retrieval),
        ("--eval-judge", inputs.eval_judge),
        ("--eval-image", inputs.eval_image),
        ("--eval-provenance", inputs.eval_provenance),
        ("--drills", inputs.drills),
        ("--smoke-checks", inputs.smoke_checks),
    ):
        if path is not None:
            argv += [flag, str(path)]
    return argv


def test_decision_dated_today_is_accepted(tmp_path: Path) -> None:
    signoffs = _all_approved(tmp_path, product={"decision_date": date(2026, 12, 10).isoformat()})

    assert release_report.build_report(_inputs(tmp_path, signoffs=signoffs), NOW).ready


RETRIEVAL: Final = release_report.EVAL_NAMES[EvalKind.RETRIEVAL]
JUDGE: Final = release_report.EVAL_NAMES[EvalKind.JUDGE]
IMAGE: Final = release_report.EVAL_NAMES[EvalKind.IMAGE]
NO_PROVENANCE: Final = "no provenance (commit, image_digest, source_environment are required)"
STAGING_APPROVAL: Final = {
    "approved_by": "Prabhu",
    "approved_on": "2026-12-08",
    "evidence": EVIDENCE,
}


def _evals_with(folder: Path, source: str = "staging", **changes: dict[str, Any] | None) -> Any:
    # All three eval outputs and their provenance file, with changes to some entries.
    folder.mkdir()
    outputs = {
        EvalKind.RETRIEVAL: _retrieval_output(folder / "retrieval.json"),
        EvalKind.JUDGE: _judge_output(folder / "judge.json"),
        EvalKind.IMAGE: _image_output(folder / "image.json"),
    }
    return {
        "eval_retrieval": outputs[EvalKind.RETRIEVAL],
        "eval_judge": outputs[EvalKind.JUDGE],
        "eval_image": outputs[EvalKind.IMAGE],
        "eval_provenance": _eval_provenance(folder / "evals.json", outputs, source, **changes),
    }


def _staging_cases(tmp_path: Path) -> dict[str, tuple[dict[str, Any], tuple[str, ...]]]:
    # A staging report with one input missing, empty, pending, without provenance, with partial
    # provenance or with provenance for another build or source: overrides and the blockers.
    other_commit = f"recorded commit {OTHER_COMMIT}, report is for {COMMIT}"
    other_digest = f"recorded image_digest {OTHER_DIGEST}, report is for {DIGEST}"
    from_production = "recorded source_environment production, report accepts staging"
    drill = "drill provider-outage"
    smoke = "smoke check health-and-sign-in"
    return {
        "no-drills-file": (
            {"drills": None},
            ("failure drills: not run (run them, then pass --drills)",),
        ),
        "empty-drills": (
            {"drills": _write(tmp_path / "empty.json", '{"drills": []}')},
            ("failure drills: the drills file lists none",),
        ),
        "no-retrieval-eval": ({"eval_retrieval": None}, (f"{RETRIEVAL}: not run",)),
        "no-judge-eval": ({"eval_judge": None}, (f"{JUDGE}: not run",)),
        "empty-judge-eval": (
            {"eval_judge": _write(tmp_path / "j.json", "[]")},
            (f"{JUDGE}: not run",),
        ),
        "no-image-eval": ({"eval_image": None}, (f"{IMAGE}: not run",)),
        "image-eval-without-models": (
            {"eval_image": _write(tmp_path / "i.json", '{"textract": {"a": {}}, "models": []}')},
            (f"{IMAGE}: vision judge: not run",),
        ),
        "pending-policy-bundle": (
            {"policy_bundle": _bundle(tmp_path / "b.json", "PENDING")},
            ("policy bundle nrc-ipb-candidate 0.3.0: approval PENDING, not APPROVED",),
        ),
        "junit-without-provenance": (
            {"junit": (_write(tmp_path / "unit.xml", PASSING_JUNIT),)},
            (f"suite unit: {NO_PROVENANCE}",),
        ),
        "junit-without-image-digest": (
            {"junit": (_junit(tmp_path / "jd" / "unit.xml", image_digest=None),)},
            ("suite unit: provenance has no image_digest",),
        ),
        "junit-without-source": (
            {"junit": (_junit(tmp_path / "js" / "unit.xml", source_environment=None),)},
            ("suite unit: provenance has no source_environment",),
        ),
        "junit-for-another-commit": (
            {"junit": (_junit(tmp_path / "jc" / "unit.xml", commit=OTHER_COMMIT),)},
            (f"suite unit: {other_commit}",),
        ),
        "junit-for-another-image": (
            {"junit": (_junit(tmp_path / "ji" / "unit.xml", image_digest=OTHER_DIGEST),)},
            (f"suite unit: {other_digest}",),
        ),
        "junit-from-production": (
            {"junit": (_junit(tmp_path / "jp" / "unit.xml", source="production"),)},
            ("suite unit: recorded source_environment production, report accepts staging or ci",),
        ),
        "no-eval-provenance-file": (
            {"eval_provenance": None},
            (
                f"{RETRIEVAL}: {NO_PROVENANCE}",
                f"{JUDGE}: {NO_PROVENANCE}",
                f"{IMAGE}: {NO_PROVENANCE}",
            ),
        ),
        "retrieval-without-provenance-entry": (
            _evals_with(tmp_path / "e-none", retrieval=None),
            (f"{RETRIEVAL}: {NO_PROVENANCE}",),
        ),
        "retrieval-with-empty-provenance": (
            _evals_with(tmp_path / "e-empty", retrieval={"provenance": {}}),
            (f"{RETRIEVAL}: {NO_PROVENANCE}",),
        ),
        "judge-provenance-without-commit": (
            _evals_with(tmp_path / "e-commit", judge={"provenance": _provenance(commit=None)}),
            (f"{JUDGE}: provenance has no commit",),
        ),
        "image-provenance-without-digest-and-source": (
            _evals_with(
                tmp_path / "e-partial",
                image={"provenance": _provenance(image_digest=None, source_environment=None)},
            ),
            (
                f"{IMAGE}: provenance has no image_digest",
                f"{IMAGE}: provenance has no source_environment",
            ),
        ),
        "judge-provenance-for-another-commit": (
            _evals_with(
                tmp_path / "e-other-commit", judge={"provenance": _provenance(commit=OTHER_COMMIT)}
            ),
            (f"{JUDGE}: {other_commit}",),
        ),
        "image-provenance-for-another-image": (
            _evals_with(
                tmp_path / "e-other-image",
                image={"provenance": _provenance(image_digest=OTHER_DIGEST)},
            ),
            (f"{IMAGE}: {other_digest}",),
        ),
        "retrieval-provenance-from-production": (
            _evals_with(tmp_path / "e-prod", retrieval={"provenance": _provenance("production")}),
            (f"{RETRIEVAL}: {from_production}",),
        ),
        "retrieval-provenance-for-another-file": (
            _evals_with(tmp_path / "e-file", retrieval={"output_sha256": "0" * 64}),
            (f"{RETRIEVAL}: provenance output_sha256 is not the sha256 of retrieval.json",),
        ),
        "drill-without-provenance": (
            {"drills": _drills(tmp_path / "d-none.json", provenance=None)},
            (f"{drill}: {NO_PROVENANCE}",),
        ),
        "drill-without-image-digest": (
            {
                "drills": _drills(
                    tmp_path / "d-part.json", provenance=_provenance(image_digest=None)
                )
            },
            (f"{drill}: provenance has no image_digest",),
        ),
        "drill-on-another-commit": (
            {"drills": _drills(tmp_path / "d-c.json", provenance=_provenance(commit=OTHER_COMMIT))},
            (f"{drill}: {other_commit}",),
        ),
        "drill-on-another-image": (
            {
                "drills": _drills(
                    tmp_path / "d-i.json", provenance=_provenance(image_digest=OTHER_DIGEST)
                )
            },
            (f"{drill}: {other_digest}",),
        ),
        "drill-from-production": (
            {"drills": _drills(tmp_path / "d-p.json", provenance=_provenance("production"))},
            (f"{drill}: {from_production}",),
        ),
        "smoke-check-failed": (
            {"smoke_checks": _smoke_checks(tmp_path / "s-f.json", "FAILED")},
            (f"{smoke} failed",),
        ),
        "empty-smoke-checks": (
            {"smoke_checks": _write(tmp_path / "s-e.json", '{"smoke_checks": []}')},
            ("smoke checks: the smoke checks file lists none",),
        ),
        "smoke-check-without-provenance": (
            {"smoke_checks": _smoke_checks(tmp_path / "s-n.json", provenance=None)},
            (f"{smoke}: {NO_PROVENANCE}",),
        ),
        "smoke-check-without-commit": (
            {
                "smoke_checks": _smoke_checks(
                    tmp_path / "s-c.json", provenance=_provenance(commit=None)
                )
            },
            (f"{smoke}: provenance has no commit",),
        ),
        "smoke-check-for-another-image": (
            {
                "smoke_checks": _smoke_checks(
                    tmp_path / "s-i.json", provenance=_provenance(image_digest=OTHER_DIGEST)
                )
            },
            (f"{smoke}: {other_digest}",),
        ),
        "smoke-check-from-production": (
            {
                "smoke_checks": _smoke_checks(
                    tmp_path / "s-p.json", provenance=_provenance("production")
                )
            },
            (f"{smoke}: {from_production}",),
        ),
    }


STAGING_CASES: Final = (
    "no-drills-file",
    "empty-drills",
    "no-retrieval-eval",
    "no-judge-eval",
    "empty-judge-eval",
    "no-image-eval",
    "image-eval-without-models",
    "pending-policy-bundle",
    "junit-without-provenance",
    "junit-without-image-digest",
    "junit-without-source",
    "junit-for-another-commit",
    "junit-for-another-image",
    "junit-from-production",
    "no-eval-provenance-file",
    "retrieval-without-provenance-entry",
    "retrieval-with-empty-provenance",
    "judge-provenance-without-commit",
    "image-provenance-without-digest-and-source",
    "judge-provenance-for-another-commit",
    "image-provenance-for-another-image",
    "retrieval-provenance-from-production",
    "retrieval-provenance-for-another-file",
    "drill-without-provenance",
    "drill-without-image-digest",
    "drill-on-another-commit",
    "drill-on-another-image",
    "drill-from-production",
    "smoke-check-failed",
    "empty-smoke-checks",
    "smoke-check-without-provenance",
    "smoke-check-without-commit",
    "smoke-check-for-another-image",
    "smoke-check-from-production",
)


def _assert_require_ready_fails(
    inputs: Inputs, blockers: tuple[str, ...], out_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = release_report.build_report(inputs, NOW)
    status = release_report.main([*_argv(inputs), "--out-dir", str(out_dir), "--require-ready"])

    assert report.blockers == blockers
    assert status == release_report.EXIT_NOT_READY
    assert "Release ready: NO" in capsys.readouterr().out


@pytest.mark.parametrize("case", STAGING_CASES)
def test_require_ready_fails_on_each_missing_or_mismatched_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    overrides, blockers = _staging_cases(tmp_path)[case]

    _assert_require_ready_fails(_inputs(tmp_path, **overrides), blockers, tmp_path / "out", capsys)


def _production_cases(tmp_path: Path) -> dict[str, tuple[dict[str, Any], tuple[str, ...]]]:
    # A production report: smoke checks are required and must come from production; a drill
    # from staging counts only when destructive, approved and on the same build.
    from_staging = "recorded source_environment staging, report accepts production"
    drill = "drill provider-outage"
    smoke = "smoke check health-and-sign-in"
    staging_only = (
        f"{drill}: staging evidence counts for production only for a destructive drill with a "
        "staging_approval"
    )
    return {
        "no-smoke-checks": (
            {"smoke_checks": None},
            ("production smoke checks: not run (run them, then pass --smoke-checks)",),
        ),
        "smoke-check-from-staging": (
            {"smoke_checks": _smoke_checks(tmp_path / "s-s.json", provenance=_provenance())},
            (f"{smoke}: {from_staging}",),
        ),
        "smoke-check-without-provenance": (
            {"smoke_checks": _smoke_checks(tmp_path / "s-n.json", provenance=None)},
            (f"{smoke}: {NO_PROVENANCE}",),
        ),
        "junit-from-staging": (
            {"junit": (_junit(tmp_path / "j" / "unit.xml"),)},
            ("suite unit: recorded source_environment staging, report accepts production or ci",),
        ),
        "evals-from-staging": (
            _evals_with(tmp_path / "e"),
            (
                f"{RETRIEVAL}: {from_staging}",
                f"{JUDGE}: {from_staging}",
                f"{IMAGE}: {from_staging}",
            ),
        ),
        "staging-drill-without-approval": (
            {"drills": _drills(tmp_path / "d-a.json", destructive=True)},
            (staging_only,),
        ),
        "staging-drill-not-destructive": (
            {"drills": _drills(tmp_path / "d-d.json", staging_approval=STAGING_APPROVAL)},
            (staging_only,),
        ),
        "staging-drill-on-another-image": (
            {
                "drills": _drills(
                    tmp_path / "d-i.json",
                    provenance=_provenance(image_digest=OTHER_DIGEST),
                    destructive=True,
                    staging_approval=STAGING_APPROVAL,
                )
            },
            (f"{drill}: recorded image_digest {OTHER_DIGEST}, report is for {DIGEST}",),
        ),
        "staging-drill-on-another-commit": (
            {
                "drills": _drills(
                    tmp_path / "d-c.json",
                    provenance=_provenance(commit=OTHER_COMMIT),
                    destructive=True,
                    staging_approval=STAGING_APPROVAL,
                )
            },
            (f"{drill}: recorded commit {OTHER_COMMIT}, report is for {COMMIT}",),
        ),
        "staging-drill-without-source": (
            {
                "drills": _drills(
                    tmp_path / "d-s.json",
                    provenance=_provenance(source_environment=None),
                    destructive=True,
                    staging_approval=STAGING_APPROVAL,
                )
            },
            (f"{drill}: provenance has no source_environment",),
        ),
    }


@pytest.mark.parametrize(
    "case",
    [
        "no-smoke-checks",
        "smoke-check-from-staging",
        "smoke-check-without-provenance",
        "junit-from-staging",
        "evals-from-staging",
        "staging-drill-without-approval",
        "staging-drill-not-destructive",
        "staging-drill-on-another-image",
        "staging-drill-on-another-commit",
        "staging-drill-without-source",
    ],
)
def test_production_require_ready_fails_on_each_missing_or_mismatched_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    overrides, blockers = _production_cases(tmp_path)[case]
    inputs = _inputs(tmp_path, Environment.PRODUCTION, **overrides)

    _assert_require_ready_fails(inputs, blockers, tmp_path / "out", capsys)


def test_require_ready_passes_when_every_input_matches_the_build(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _inputs(tmp_path)

    status = release_report.main(
        [*_argv(inputs), "--out-dir", str(tmp_path / "out"), "--require-ready"]
    )

    assert status == 0
    assert "Release ready: YES" in capsys.readouterr().out
    report = release_report.build_report(inputs, NOW)
    matched = release_report.Provenance(
        commit=COMMIT, image_digest=DIGEST, source_environment="staging"
    )
    assert report.suites[0].provenance == matched
    assert {run.provenance for run in report.evals} == {matched}
    assert report.drills is not None
    assert report.drills[0].provenance == matched
    assert report.open_items == (
        f"{JUDGE}: mistral.mistral-large-3-675b-instruct: no pass mark defined by the script; "
        "signers judge the numbers",
        f"{IMAGE}: Textract OCR: no pass mark defined by the script; signers judge the numbers",
        f"{IMAGE}: mistral.mistral-large-3-675b-instruct: no pass mark defined by the script; "
        "signers judge the numbers",
        f"{RETRIEVAL}: labelled by 'developer (synthetic)'",
    )
    markdown = release_report.report_markdown(report)
    shown = f"{COMMIT[:12]} / {'ab' * 6} / staging"
    assert f"| PASSED | {shown} |" in markdown
    assert f"- Provenance: {shown}" in markdown


def test_production_accepts_an_approved_same_image_staging_drill_and_shows_its_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    drills = _drills(
        tmp_path / "drills.json",
        name="database-restore",
        provenance=_provenance("staging"),
        destructive=True,
        staging_approval=STAGING_APPROVAL,
    )
    inputs = _inputs(tmp_path, Environment.PRODUCTION, drills=drills)

    status = release_report.main(
        [*_argv(inputs), "--out-dir", str(tmp_path / "out"), "--require-ready"]
    )
    report = release_report.build_report(inputs, NOW)

    assert status == 0, report.blockers
    assert "Release ready: YES" in capsys.readouterr().out
    markdown = release_report.report_markdown(report)
    assert (
        "| staging, standing in for production (destructive; approved by Prabhu on 2026-12-08, "
        f"{EVIDENCE}) |" in markdown
    )
    assert (
        f"| health-and-sign-in | PASSED | 2026-12-09 | {COMMIT[:12]} / {'ab' * 6} / production |"
        in (markdown)
    )
    data = json.loads(release_report.report_json(report))
    assert data["drills"][0]["provenance"]["source_environment"] == "staging"
    assert data["drills"][0]["staging_approval"]["approved_by"] == "Prabhu"
    assert data["smoke_checks"][0]["provenance"]["source_environment"] == "production"


def test_staging_report_does_not_require_smoke_checks(tmp_path: Path) -> None:
    report = release_report.build_report(_inputs(tmp_path, smoke_checks=None), NOW)

    assert report.ready, report.blockers
    assert "## Smoke checks\n\nNot given." in release_report.report_markdown(report)


def test_junit_recording_two_commits_is_an_invalid_input(tmp_path: Path) -> None:
    suite = '<testsuite name="{0}" tests="1"><properties><property name="commit" value="{1}"/>'
    suite += '</properties><testcase classname="t" name="x"/></testsuite>'
    xml = f"<testsuites>{suite.format('a', COMMIT)}{suite.format('b', OTHER_COMMIT)}</testsuites>"

    with pytest.raises(ReportInputError, match=r"unit\.xml: records two values for commit"):
        release_report.parse_junit(_write(tmp_path / "unit.xml", xml))


def test_eval_listed_twice_in_the_provenance_file_is_an_invalid_input(tmp_path: Path) -> None:
    entry = {"eval": "judge", "output_sha256": "0" * 64, "provenance": _provenance()}
    path = _write(tmp_path / "evals.json", json.dumps({"evals": [entry, entry]}))

    with pytest.raises(ReportInputError, match=r"evals\.json: eval judge is listed twice"):
        release_report.build_report(_inputs(tmp_path, eval_provenance=path), NOW)


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_ci_labelled_suite_for_the_same_build_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], environment: Environment
) -> None:
    junit = _junit(tmp_path / "ci" / "unit.xml", source="ci")
    inputs = _inputs(tmp_path, environment, junit=(junit,))

    status = release_report.main(
        [*_argv(inputs), "--out-dir", str(tmp_path / "out"), "--require-ready"]
    )

    assert status == 0, release_report.build_report(inputs, NOW).blockers
    assert "Release ready: YES" in capsys.readouterr().out
    markdown = release_report.report_markdown(release_report.build_report(inputs, NOW))
    assert f"{COMMIT[:12]} / {'ab' * 6} / ci |" in markdown


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
@pytest.mark.parametrize(
    ("changes", "blocker"),
    [
        ({"commit": OTHER_COMMIT}, f"recorded commit {OTHER_COMMIT}, report is for {COMMIT}"),
        (
            {"image_digest": OTHER_DIGEST},
            f"recorded image_digest {OTHER_DIGEST}, report is for {DIGEST}",
        ),
    ],
)
def test_ci_labelled_suite_for_another_build_blocks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    environment: Environment,
    changes: dict[str, str],
    blocker: str,
) -> None:
    junit = _junit(tmp_path / "ci" / "unit.xml", source="ci", **changes)
    inputs = _inputs(tmp_path, environment, junit=(junit,))

    _assert_require_ready_fails(inputs, (f"suite unit: {blocker}",), tmp_path / "out", capsys)
