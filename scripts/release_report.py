"""Gather one versioned release readiness report per build (NRC-28).

Usage (offline: no database, no provider calls, no secrets read):
    uv run python -m scripts.release_report --commit <40-hex sha> --image-digest sha256:<hex>
        --environment staging|production [--junit <file> ...] [--eval-retrieval <file>]
        [--eval-judge <file>] [--eval-image <file>] [--eval-provenance <file>]
        [--drills <file>] [--smoke-checks <file>] [--signoffs docs/release/signoffs.json]
        [--out-dir release-reports] [--require-ready]

The build is the git commit and the API image digest the deploy workflow records. The report
gathers, for that build and environment:
- the policy bundle document's version and the pinned model and API versions (the chart values
  for the environment over the settings defaults, checked against the lists pinned in the code),
- each provider mode from the chart values, labelled real, simulated or off,
- test suite results from pytest JUnit XML (one suite per file, named by the file),
- the outputs of scripts.eval_retrieval, eval_judge and eval_image (--json-out / --out-json) with
  their thresholds where the script defines one,
- failure drill results and, for production, the post-deploy smoke checks,
- the sign-offs, checked: an inconsistent record stops the script with exit status 2.

Every test suite, eval output, drill and smoke check must carry provenance: the commit, the image
digest and the environment the evidence came from (source_environment). Missing, partial or
mismatched provenance is a blocker. Test suites may also come from "ci", and an approved
destructive drill run on staging with the same build stands in for production (shown as such).

It writes release-<environment>-<commit>-<digest>.md and .json to --out-dir. "Release ready" is
NO while any sign-off isn't APPROVED or any blocker is listed. Missing evidence is a blocker: no
drills, an eval not run, no production smoke checks, a policy bundle not APPROVED, or evidence
without provenance for this build. Only setting names, modes, model ids and versions are read from
the chart values; secret values are never read or written.
"""

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.core.config import Settings
from app.services.judging import IMAGE_PROMPT_TEMPLATE_VERSION, PROMPT_TEMPLATE_VERSION
from app.services.policy_context.manifest import MANIFEST_SCHEMA_VERSION, RETRIEVAL_CONFIG_VERSION
from app.services.providers.embeddings import SUPPORTED_BEDROCK_EMBEDDING_MODEL_IDS
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.text_judge import (
    SUPPORTED_BEDROCK_IMAGE_MODEL_IDS,
    SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
)

REPORT_SCHEMA: Final = "nrc.release-report/1"
ROOT: Final = Path(__file__).resolve().parent.parent
DEFAULT_SIGNOFFS: Final = ROOT / "docs" / "release" / "signoffs.json"
DEFAULT_CHART: Final = ROOT / "deploy" / "helm" / "nrc-marketing-api"
DEFAULT_POLICY_BUNDLE: Final = ROOT / "scripts" / "data" / "nrc-ipb-candidate-bundle-v0.3.json"
DEFAULT_OUT_DIR: Final = ROOT / "release-reports"
# Inputs are CI artifacts and eval outputs; anything bigger is not one of them.
MAX_INPUT_BYTES: Final = 50 * 1024 * 1024
SIMULATOR_PREFIX: Final = "simulator:"
EXIT_NOT_READY: Final = 1
EXIT_INVALID: Final = 2
_COMMIT: Final = re.compile(r"[0-9a-f]{40}", re.ASCII)
_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_ENV_LINE: Final = re.compile(r"^  ([A-Z][A-Z0-9_]*): *(.*?) *$", re.MULTILINE | re.ASCII)
# Provider switches: the setting and what it controls. "simulator" is labelled simulated.
PROVIDER_MODES: Final[Mapping[str, str]] = {
    "VALIDATION_MODEL_MODE": "Text judge (Bedrock)",
    "IMAGE_VALIDATION_MODE": "Image validation (Textract OCR and vision judge)",
    "EMBEDDING_MODE": "Policy embeddings (Bedrock)",
    "GENERATION_MODE": "Image generation (Higgsfield)",
    "PUBLISHING_MODE": "Publishing (Meta and other channels)",
    "ADS_MODE": "Ads (Meta Marketing API)",
    "MALWARE_SCAN_MODE": "Malware scan (GuardDuty)",
}
# Model ids and API versions a release pins, with the code's list of approved values (None: a
# version string pinned by its pattern in the settings).
PINNED_SETTINGS: Final[Mapping[str, frozenset[str] | None]] = {
    "BEDROCK_VALIDATION_MODEL_ID": SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    "BEDROCK_VALIDATION_FALLBACK_MODEL_ID": SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    "BEDROCK_SUGGESTION_MODEL_ID": SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    "BEDROCK_SUGGESTION_FALLBACK_MODEL_ID": SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    "BEDROCK_IMAGE_MODEL_ID": SUPPORTED_BEDROCK_IMAGE_MODEL_IDS,
    "BEDROCK_IMAGE_FALLBACK_MODEL_ID": SUPPORTED_BEDROCK_IMAGE_MODEL_IDS,
    "BEDROCK_EMBEDDING_MODEL_ID": SUPPORTED_BEDROCK_EMBEDDING_MODEL_IDS,
    "HIGGSFIELD_MODEL": frozenset(PINNED_MODELS),
    "HIGGSFIELD_MODELS": frozenset(PINNED_MODELS),
    "META_GRAPH_VERSION": None,
    "LINKEDIN_API_VERSION": None,
    "THREADS_API_VERSION": None,
}
CODE_VERSIONS: Final[Mapping[str, str]] = {
    "Text judge prompt": PROMPT_TEMPLATE_VERSION,
    "Image judge prompt": IMAGE_PROMPT_TEMPLATE_VERSION,
    "Retrieval config": str(RETRIEVAL_CONFIG_VERSION),
    "Context manifest schema": str(MANIFEST_SCHEMA_VERSION),
    "OCR engine": TEXTRACT_ENGINE_VERSION,
}
# The only threshold an eval script defines: eval_retrieval exits non-zero below 100%.
RETRIEVAL_THRESHOLD: Final = "mandatory-rule coverage = 100%"
# The provenance every piece of evidence records; in JUnit XML as <testsuite> properties of
# these names (pytest: record_testsuite_property).
PROVENANCE_FIELDS: Final = ("commit", "image_digest", "source_environment")
_PROPERTY_MAX_CHARS: Final = 100
# Test suites run in CI against the build, not in an environment: "ci" is accepted for them.
CI_SOURCE: Final = "ci"
_SHA256: Final = re.compile(r"[0-9a-f]{64}", re.ASCII)
_MODE_LABELS: Final[Mapping[str, str]] = {"live": "real", "simulator": "simulated", "off": "off"}


class ReportInputError(Exception):
    # An input can't be read or is inconsistent: no report is written.
    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)


class Role(StrEnum):
    PRODUCT = "product"
    OPS = "ops"
    POLICY = "policy"
    SECURITY = "security"


class Decision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    PENDING = "PENDING"


class Environment(StrEnum):
    STAGING = "staging"
    PRODUCTION = "production"


class RunLabel(StrEnum):
    REAL = "real"
    SIMULATED = "simulated"
    OFF = "off"
    UNKNOWN = "unknown"


class Outcome(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    # Measured, but the script defines no pass mark.
    REPORTED = "REPORTED"
    NOT_RUN = "not run"


def _commit(value: str) -> str:
    if not _COMMIT.fullmatch(value):
        raise ValueError(f"commit must be a full 40-character lower-case sha, got {value!r}")
    return value


def _digest(value: str) -> str:
    if not _DIGEST.fullmatch(value):
        raise ValueError(f"image digest must be sha256:<64 lower-case hex>, got {value!r}")
    return value


def _sha256(value: str) -> str:
    if not _SHA256.fullmatch(value):
        raise ValueError(f"output_sha256 must be 64 lower-case hex, got {value!r}")
    return value


def _https(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError(f"evidence must be an https link, got {value!r}")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Loose(BaseModel):
    # Eval outputs carry far more than the report needs: read only the summary fields.
    model_config = ConfigDict(extra="ignore", frozen=True)


class Build(_Strict):
    commit: Annotated[str, AfterValidator(_commit)]
    image_digest: Annotated[str, AfterValidator(_digest)]

    @property
    def name(self) -> str:
        return f"{self.commit[:12]}-{self.image_digest.removeprefix('sha256:')[:12]}"


class SignOff(_Strict):
    # role stays a string so an unknown role is reported by name, not as a schema error.
    role: str
    signer: str | None = Field(default=None, min_length=1, max_length=80)
    signer_confirmed: bool = False
    decision: Decision
    decision_date: date | None = None
    build: Build | None = None
    evidence: Annotated[str, AfterValidator(_https)] | None = None
    # People who supply evidence for this role: not signers.
    evidence_from: tuple[str, ...] = ()
    note: str = ""


class SignOffFile(_Strict):
    note: str = Field(alias="_note")
    schema_version: Literal[1]
    signoffs: tuple[SignOff, ...]


class Provenance(_Strict):
    # Where a piece of evidence came from. Every field is optional here so that a missing or
    # partial record is listed as a blocker by name instead of stopping the script.
    commit: str | None = Field(default=None, max_length=_PROPERTY_MAX_CHARS)
    image_digest: str | None = Field(default=None, max_length=_PROPERTY_MAX_CHARS)
    source_environment: str | None = Field(default=None, max_length=_PROPERTY_MAX_CHARS)

    def values(self) -> dict[str, str | None]:
        return {
            "commit": self.commit,
            "image_digest": self.image_digest,
            "source_environment": self.source_environment,
        }


class StagingApproval(_Strict):
    # Who agreed that a destructive drill's staging run stands in for production.
    approved_by: str = Field(min_length=1, max_length=80)
    approved_on: date
    evidence: Annotated[str, AfterValidator(_https)]


class DrillRun(_Strict):
    name: str = Field(min_length=1, max_length=120)
    outcome: Literal[Outcome.PASSED, Outcome.FAILED]
    run_on: date
    # The deployment the drill ran against: checked against the report's build and environment.
    provenance: Provenance | None = None
    # A drill that breaks the environment it runs in (outage, failover, restore).
    destructive: bool = False
    staging_approval: StagingApproval | None = None
    # Whether the providers in the drill were real or simulators.
    provider_mode: Literal[RunLabel.REAL, RunLabel.SIMULATED]
    evidence: Annotated[str, AfterValidator(_https)]
    note: str = ""

    def stands_in_from_staging(self, environment: Environment) -> bool:
        # Staging evidence counts for production only for an approved destructive drill.
        return (
            environment == Environment.PRODUCTION
            and self.destructive
            and self.staging_approval is not None
        )


class DrillFile(_Strict):
    # An empty list is read, then reported as a blocker: no drill is no evidence.
    drills: tuple[DrillRun, ...]


class SmokeCheck(_Strict):
    # A check run against the environment right after the deploy (health, sign-in, one read).
    name: str = Field(min_length=1, max_length=120)
    outcome: Literal[Outcome.PASSED, Outcome.FAILED]
    run_on: date
    provenance: Provenance | None = None
    evidence: Annotated[str, AfterValidator(_https)]
    note: str = ""


class SmokeCheckFile(_Strict):
    smoke_checks: tuple[SmokeCheck, ...]


class EvalKind(StrEnum):
    RETRIEVAL = "retrieval"
    JUDGE = "judge"
    IMAGE = "image"


class EvalProvenance(_Strict):
    eval: EvalKind
    # sha256 of the eval output file: ties this record to that exact file.
    output_sha256: Annotated[str, AfterValidator(_sha256)]
    provenance: Provenance | None = None


class EvalProvenanceFile(_Strict):
    evals: tuple[EvalProvenance, ...]


class _RetrievalRatio(_Loose):
    found: int
    expected: int


class _RetrievalGroup(_Loose):
    cases: int
    mandatory_coverage: _RetrievalRatio
    evidence_recall: _RetrievalRatio
    search_recall: _RetrievalRatio
    latency_p50_ms: float
    latency_p95_ms: float


class _RetrievalOutput(_Loose):
    labelled_by: str
    policy_bundle_id: str
    policy_bundle_version: int
    retrieval_mode: str
    embedding_model_id: str | None
    overall: _RetrievalGroup


class _JudgeModel(_Loose):
    model_id: str
    calls: int
    valid: int
    access_error: str | None = None
    stopped_for_budget: bool = False
    violations: int
    missed: int
    false_flags: int
    cost_usd: str


class _RuleCount(_Loose):
    violations: int
    missed: int


class _ImageModel(_Loose):
    model_id: str
    calls: int
    valid: int
    stopped_for_budget: bool = False
    mandatory: _RuleCount
    false_flags: int
    cost_usd: str


class _ImageOutput(_Loose):
    textract: dict[str, dict[str, Any]]
    models: tuple[_ImageModel, ...]


# eval_judge writes a JSON list of model reports; eval_image and eval_retrieval one object.
_JUDGE_OUTPUT: Final = TypeAdapter(tuple[_JudgeModel, ...])
_IMAGE_OUTPUT: Final = TypeAdapter(_ImageOutput)
_RETRIEVAL_OUTPUT: Final = TypeAdapter(_RetrievalOutput)
_DRILL_FILE: Final = TypeAdapter(DrillFile)
_SMOKE_FILE: Final = TypeAdapter(SmokeCheckFile)
_EVAL_PROVENANCE_FILE: Final = TypeAdapter(EvalProvenanceFile)
EVAL_NAMES: Final[Mapping[EvalKind, str]] = {
    EvalKind.RETRIEVAL: "Policy retrieval (scripts.eval_retrieval)",
    EvalKind.JUDGE: "Text judge (scripts.eval_judge)",
    EvalKind.IMAGE: "Image validation (scripts.eval_image)",
}


@dataclass(frozen=True, slots=True)
class Suite:
    name: str
    tests: int
    passed: int
    failed: int
    errors: int
    skipped: int
    outcome: Outcome
    failing: tuple[str, ...]
    # Tests run offline against fakes and simulators.
    label: RunLabel = RunLabel.SIMULATED
    # From the PROVENANCE_FIELDS properties; None when the file records none of them.
    provenance: Provenance | None = None


@dataclass(frozen=True, slots=True)
class EvalRun:
    name: str
    outcome: Outcome
    label: RunLabel
    threshold: str | None = None
    source: str | None = None
    metrics: dict[str, str] = field(default_factory=dict)
    provenance: Provenance | None = None


@dataclass(frozen=True, slots=True)
class ProviderMode:
    setting: str
    controls: str
    value: str
    label: RunLabel


@dataclass(frozen=True, slots=True)
class PinnedValue:
    setting: str
    value: str | None
    pinned: bool | None


@dataclass(frozen=True, slots=True)
class Deployment:
    values_file: str | None
    app_env: str
    providers: tuple[ProviderMode, ...]
    pinned: tuple[PinnedValue, ...]
    code_versions: dict[str, str]


@dataclass(frozen=True, slots=True)
class PolicyBundleInfo:
    source: str
    bundle_id: str
    bundle_version: str
    status: str
    approval_status: str
    content_sha256: str
    is_synthetic: bool


@dataclass(frozen=True, slots=True)
class Report:
    schema: str
    generated_at: datetime
    environment: Environment
    build: Build
    ready: bool
    blockers: tuple[str, ...]
    open_items: tuple[str, ...]
    signoffs: tuple[SignOff, ...]
    suites: tuple[Suite, ...]
    evals: tuple[EvalRun, ...]
    drills: tuple[DrillRun, ...] | None
    smoke_checks: tuple[SmokeCheck, ...] | None
    deployment: Deployment
    policy_bundle: PolicyBundleInfo


@dataclass(frozen=True, slots=True)
class Inputs:
    build: Build
    environment: Environment
    signoffs: Path = DEFAULT_SIGNOFFS
    junit: tuple[Path, ...] = ()
    eval_retrieval: Path | None = None
    eval_judge: Path | None = None
    eval_image: Path | None = None
    eval_provenance: Path | None = None
    drills: Path | None = None
    smoke_checks: Path | None = None
    chart: Path = DEFAULT_CHART
    policy_bundle: Path = DEFAULT_POLICY_BUNDLE


# ---- sign-offs ---------------------------------------------------------------------------------


def load_signoffs(path: Path) -> SignOffFile:
    try:
        return SignOffFile.model_validate_json(_read(path))
    except ValidationError as error:
        raise ReportInputError([f"{path.name}: {_errors(error)}"]) from None


def check_signoffs(signoffs: Sequence[SignOff], build: Build, today: date) -> list[str]:
    # Every inconsistency in the file; empty when it is consistent with this build.
    problems: list[str] = []
    known = {role.value for role in Role}
    seen: set[str] = set()
    for record in signoffs:
        if record.role not in known:
            problems.append(f"unknown role {record.role!r}")
        elif record.role in seen:
            problems.append(f"role {record.role!r} is listed twice")
        seen.add(record.role)
        if record.decision != Decision.PENDING:
            problems += _decision_problems(record, build, today)
    problems += [f"role {role!r} has no record" for role in sorted(known - seen)]
    return problems


def _decision_problems(record: SignOff, build: Build, today: date) -> list[str]:
    where = f"{record.role} {record.decision}"
    problems = [
        f"{where} without {what}"
        for what, missing in (
            ("a signer", record.signer is None),
            ("a decision date", record.decision_date is None),
            ("a build", record.build is None),
            ("an evidence link", record.evidence is None),
        )
        if missing
    ]
    if record.signer is not None and not record.signer_confirmed:
        problems.append(f"{where} by {record.signer}, who is not a confirmed signer")
    if record.decision_date is not None and record.decision_date > today:
        problems.append(f"{where} dated in the future ({record.decision_date})")
    if record.build is not None and record.build != build:
        problems.append(
            f"{where} build mismatch: signed {record.build.name}, report is for {build.name}"
        )
    return problems


# ---- test suites -------------------------------------------------------------------------------


def parse_junit(path: Path) -> Suite:
    # Counts from the test cases (names only: messages and captured output can hold anything).
    text = _read(path)
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ReportInputError([f"{path.name}: DTDs and entities are not accepted"])
    try:
        root = ElementTree.fromstring(text)  # noqa: S314  # DTDs refused above; our CI's file
    except ElementTree.ParseError as error:
        raise ReportInputError([f"{path.name}: not JUnit XML ({error})"]) from None
    failed: list[str] = []
    errored: list[str] = []
    skipped = tests = 0
    for case in root.iter("testcase"):
        tests += 1
        name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
        if case.find("failure") is not None:
            failed.append(name)
        elif case.find("error") is not None:
            errored.append(name)
        elif case.find("skipped") is not None:
            skipped += 1
    bad = len(failed) + len(errored)
    return Suite(
        name=path.stem,
        tests=tests,
        passed=tests - bad - skipped,
        failed=len(failed),
        errors=len(errored),
        skipped=skipped,
        # An empty suite proves nothing.
        outcome=Outcome.FAILED if bad or tests == 0 else Outcome.PASSED,
        failing=tuple(failed + errored),
        provenance=_junit_provenance(root, path),
    )


def _junit_provenance(root: ElementTree.Element, path: Path) -> Provenance | None:
    recorded: dict[str, str] = {}
    for suite in root.iter("testsuite"):
        for prop in suite.findall("properties/property"):
            name = prop.get("name", "")
            if name not in PROVENANCE_FIELDS:
                continue
            value = prop.get("value", "")[:_PROPERTY_MAX_CHARS]
            if recorded.setdefault(name, value) != value:
                raise ReportInputError([f"{path.name}: records two values for {name}"])
    return Provenance.model_validate(recorded) if recorded else None


# ---- evals -------------------------------------------------------------------------------------


def retrieval_run(path: Path | None) -> EvalRun:
    name = EVAL_NAMES[EvalKind.RETRIEVAL]
    if path is None:
        return EvalRun(name, Outcome.NOT_RUN, RunLabel.UNKNOWN, RETRIEVAL_THRESHOLD)
    data = _load(_RETRIEVAL_OUTPUT, path)
    overall = data.overall
    coverage = overall.mandatory_coverage
    complete = coverage.expected > 0 and coverage.found == coverage.expected
    model = data.embedding_model_id
    simulated = model is not None and model.startswith(SIMULATOR_PREFIX)
    return EvalRun(
        name,
        Outcome.PASSED if complete else Outcome.FAILED,
        RunLabel.SIMULATED if simulated else RunLabel.REAL,
        RETRIEVAL_THRESHOLD,
        path.name,
        {
            "cases": str(overall.cases),
            "labelled by": data.labelled_by,
            "policy bundle": f"{data.policy_bundle_id} v{data.policy_bundle_version}",
            "retrieval mode": data.retrieval_mode,
            "embedding model": model or "none (lexical)",
            "mandatory-rule coverage": _ratio(coverage),
            "evidence recall": _ratio(overall.evidence_recall),
            "search recall@k": _ratio(overall.search_recall),
            "latency p50 / p95 ms": f"{overall.latency_p50_ms:.1f} / {overall.latency_p95_ms:.1f}",
        },
    )


def judge_runs(path: Path | None) -> list[EvalRun]:
    name = EVAL_NAMES[EvalKind.JUDGE]
    if path is None:
        return [EvalRun(name, Outcome.NOT_RUN, RunLabel.UNKNOWN)]
    models = _load(_JUDGE_OUTPUT, path)
    if not models:
        return [EvalRun(name, Outcome.NOT_RUN, RunLabel.UNKNOWN, None, path.name)]
    return [
        EvalRun(
            f"{name}: {model.model_id}",
            Outcome.REPORTED,
            _model_label(model.model_id),
            None,
            path.name,
            {
                "calls (valid answers)": f"{model.calls} ({model.valid})",
                "missed mandatory violations": f"{model.missed} of {model.violations}",
                "false flags": str(model.false_flags),
                "cost USD": model.cost_usd,
                "incomplete": _incomplete(model.access_error, model.stopped_for_budget),
            },
        )
        for model in models
    ]


def image_runs(path: Path | None) -> list[EvalRun]:
    name = EVAL_NAMES[EvalKind.IMAGE]
    if path is None:
        return [EvalRun(name, Outcome.NOT_RUN, RunLabel.UNKNOWN)]
    data = _load(_IMAGE_OUTPUT, path)
    read_errors = sum("error" in result for result in data.textract.values())
    runs = [
        EvalRun(
            f"{name}: Textract OCR",
            Outcome.REPORTED if data.textract else Outcome.NOT_RUN,
            RunLabel.REAL if data.textract else RunLabel.UNKNOWN,
            None,
            path.name,
            {"images": str(len(data.textract)), "read errors": str(read_errors)},
        )
    ]
    runs += [
        EvalRun(
            f"{name}: {model.model_id}",
            Outcome.REPORTED,
            _model_label(model.model_id),
            None,
            path.name,
            {
                "calls (valid answers)": f"{model.calls} ({model.valid})",
                "missed mandatory violations": (
                    f"{model.mandatory.missed} of {model.mandatory.violations}"
                ),
                "false flags": str(model.false_flags),
                "cost USD": model.cost_usd,
                "incomplete": _incomplete(None, model.stopped_for_budget),
            },
        )
        for model in data.models
    ]
    if not data.models:
        runs.append(EvalRun(f"{name}: vision judge", Outcome.NOT_RUN, RunLabel.UNKNOWN))
    return runs


def _model_label(model_id: str) -> RunLabel:
    return RunLabel.SIMULATED if model_id.startswith(SIMULATOR_PREFIX) else RunLabel.REAL


def _incomplete(access_error: str | None, stopped_for_budget: bool) -> str:
    if access_error is not None:
        return f"yes (access error {access_error})"
    return "yes (stopped at the budget)" if stopped_for_budget else "no"


# ---- deployment configuration ------------------------------------------------------------------


def chart_env(chart: Path, environment: Environment) -> tuple[str | None, dict[str, str]]:
    # The env section of values.yaml overlaid by values-<environment>.yaml, limited to the
    # settings the report names (never a secret). The file name is None when there is none.
    wanted = set(PROVIDER_MODES) | set(PINNED_SETTINGS) | {"APP_ENV"}
    merged: dict[str, str] = {}
    overlay = chart / f"values-{environment.value}.yaml"
    found: str | None = None
    for path in (chart / "values.yaml", overlay):
        try:
            text = _read(path)
        except ReportInputError:
            continue
        if path == overlay:
            found = path.name
        merged.update(
            (key, value.strip('"').strip("'"))
            for key, value in _ENV_LINE.findall(_env_section(text))
            if key in wanted
        )
    return found, merged


def _env_section(text: str) -> str:
    match = re.search(r"^env:\n((?:[ #\n].*\n?)*)", text, re.MULTILINE)
    return match.group(1) if match else ""


def deployment(chart: Path, environment: Environment) -> Deployment:
    values_file, env = chart_env(chart, environment)
    providers = []
    for setting, controls in PROVIDER_MODES.items():
        value = env.get(setting, _default(setting))
        label = RunLabel(_MODE_LABELS.get(value, RunLabel.UNKNOWN))
        providers.append(ProviderMode(setting, controls, value, label))
    pinned = []
    for setting, allowed in PINNED_SETTINGS.items():
        configured = env.get(setting, _default(setting)) or None
        ok: bool | None = None
        if configured is not None and allowed is not None:
            ok = all(item.strip() in allowed for item in configured.split(","))
        pinned.append(PinnedValue(setting, configured, ok))
    app_env = env.get("APP_ENV", _default("APP_ENV"))
    return Deployment(values_file, app_env, tuple(providers), tuple(pinned), dict(CODE_VERSIONS))


def _default(setting: str) -> str:
    # The settings class's own default (the class only: nothing is read from the environment).
    default = Settings.model_fields[setting.lower()].default
    if isinstance(default, tuple):
        return ",".join(str(item) for item in default)
    return "" if default is None else str(default)


def policy_bundle(path: Path) -> PolicyBundleInfo:
    try:
        bundle = json.loads(_read(path))["bundle"]
        return PolicyBundleInfo(
            source=path.name,
            bundle_id=str(bundle["bundle_id"]),
            bundle_version=str(bundle["bundle_version"]),
            status=str(bundle["status"]),
            approval_status=str(bundle["approval"]["status"]),
            content_sha256=str(bundle["content_sha256"]),
            is_synthetic=bool(bundle["is_synthetic"]),
        )
    except (ValueError, KeyError, TypeError) as error:
        raise ReportInputError([f"{path.name}: not a policy bundle document ({error!r})"]) from None


# ---- the report --------------------------------------------------------------------------------


def build_report(inputs: Inputs, generated_at: datetime) -> Report:
    """Gather every input for one build and decide readiness.

    Raises:
        ReportInputError: an input can't be read, or the sign-off file is inconsistent (unknown
            or missing role, a decision without signer, date, build or evidence, build mismatch),
            or a JUnit file records two values for one provenance property, or the eval
            provenance file lists an eval twice.
    """
    signoffs = load_signoffs(inputs.signoffs).signoffs
    problems = check_signoffs(signoffs, inputs.build, generated_at.date())
    if problems:
        raise ReportInputError(problems)
    suites = tuple(parse_junit(path) for path in inputs.junit)
    recorded = load_eval_provenance(inputs.eval_provenance)
    evals = (
        *_with_provenance(recorded.get(EvalKind.RETRIEVAL), [retrieval_run(inputs.eval_retrieval)]),
        *_with_provenance(recorded.get(EvalKind.JUDGE), judge_runs(inputs.eval_judge)),
        *_with_provenance(recorded.get(EvalKind.IMAGE), image_runs(inputs.eval_image)),
    )
    drills = None if inputs.drills is None else _load(_DRILL_FILE, inputs.drills).drills
    smoke_checks = (
        None
        if inputs.smoke_checks is None
        else _load(_SMOKE_FILE, inputs.smoke_checks).smoke_checks
    )
    config = deployment(inputs.chart, inputs.environment)
    bundle = policy_bundle(inputs.policy_bundle)
    blockers = _blockers(signoffs, suites, evals, config, inputs.environment)
    blockers += [f"{run.name}: not run" for run in evals if run.outcome == Outcome.NOT_RUN]
    blockers += [
        problem
        for suite in suites
        for problem in _provenance_blockers(
            f"suite {suite.name}",
            suite.provenance,
            inputs.build,
            (inputs.environment.value, CI_SOURCE),
        )
    ]
    blockers += _eval_provenance_blockers(inputs, recorded)
    blockers += _drill_blockers(drills, inputs.build, inputs.environment)
    blockers += _smoke_check_blockers(smoke_checks, inputs.build, inputs.environment)
    if bundle.approval_status != "APPROVED":
        blockers.append(
            f"policy bundle {bundle.bundle_id} {bundle.bundle_version}: approval "
            f"{bundle.approval_status}, not APPROVED"
        )
    return Report(
        schema=REPORT_SCHEMA,
        generated_at=generated_at,
        environment=inputs.environment,
        build=inputs.build,
        ready=not blockers,
        blockers=tuple(blockers),
        open_items=tuple(_open_items(evals)),
        signoffs=signoffs,
        suites=suites,
        evals=evals,
        drills=drills,
        smoke_checks=smoke_checks,
        deployment=config,
        policy_bundle=bundle,
    )


def _blockers(
    signoffs: Sequence[SignOff],
    suites: Sequence[Suite],
    evals: Sequence[EvalRun],
    config: Deployment,
    environment: Environment,
) -> list[str]:
    blockers = [
        f"{record.role} sign-off is {record.decision}"
        for record in signoffs
        if record.decision != Decision.APPROVED
    ]
    if not suites:
        blockers.append("no test results (pass --junit)")
    blockers += [
        f"suite {suite.name} failed ({suite.failed} failed, {suite.errors} errors, "
        f"{suite.tests} tests)"
        for suite in suites
        if suite.outcome == Outcome.FAILED
    ]
    blockers += [
        f"{run.name} below its threshold ({run.threshold})"
        for run in evals
        if run.outcome == Outcome.FAILED
    ]
    if config.values_file is None:
        blockers.append(f"no chart values for {environment} (values-{environment}.yaml)")
    elif config.app_env != environment:
        blockers.append(f"the chart values set APP_ENV={config.app_env}, not {environment}")
    blockers += [
        f"{mode.setting}={mode.value} is not allowed in {environment}"
        for mode in config.providers
        if mode.label in {RunLabel.SIMULATED, RunLabel.UNKNOWN}
    ]
    blockers += [
        f"{item.setting}={item.value} is not in the code's pinned list"
        for item in config.pinned
        if item.pinned is False
    ]
    return blockers


def _provenance_blockers(
    what: str, provenance: Provenance | None, build: Build, sources: Sequence[str]
) -> list[str]:
    # Missing, partial or mismatched provenance: each is a blocker, named.
    values = provenance.values() if provenance is not None else {}
    missing = [name for name in PROVENANCE_FIELDS if values.get(name) is None]
    if len(missing) == len(PROVENANCE_FIELDS):
        return [f"{what}: no provenance ({', '.join(PROVENANCE_FIELDS)} are required)"]
    blockers = [f"{what}: provenance has no {name}" for name in missing]
    expected = {"commit": build.commit, "image_digest": build.image_digest}
    blockers += [
        f"{what}: recorded {name} {values[name]}, report is for {want}"
        for name, want in expected.items()
        if values.get(name) not in (None, want)
    ]
    source = values.get("source_environment")
    if source is not None and source not in sources:
        blockers.append(
            f"{what}: recorded source_environment {source}, report accepts {' or '.join(sources)}"
        )
    return blockers


def load_eval_provenance(path: Path | None) -> dict[EvalKind, EvalProvenance]:
    # The eval provenance file by eval; empty when none is given (every eval output then
    # becomes a blocker). An eval listed twice is an invalid input.
    if path is None:
        return {}
    recorded: dict[EvalKind, EvalProvenance] = {}
    for entry in _load(_EVAL_PROVENANCE_FILE, path).evals:
        if recorded.setdefault(entry.eval, entry) is not entry:
            raise ReportInputError([f"{path.name}: eval {entry.eval} is listed twice"])
    return recorded


def _with_provenance(entry: EvalProvenance | None, runs: Sequence[EvalRun]) -> list[EvalRun]:
    if entry is None:
        return list(runs)
    return [replace(run, provenance=entry.provenance) if run.source else run for run in runs]


def _eval_provenance_blockers(
    inputs: Inputs, recorded: Mapping[EvalKind, EvalProvenance]
) -> list[str]:
    # Each eval output given needs an entry for that exact file (by sha256) and this build.
    outputs = {
        EvalKind.RETRIEVAL: inputs.eval_retrieval,
        EvalKind.JUDGE: inputs.eval_judge,
        EvalKind.IMAGE: inputs.eval_image,
    }
    blockers: list[str] = []
    for kind, path in outputs.items():
        if path is None:
            continue
        entry = recorded.get(kind)
        what = EVAL_NAMES[kind]
        if entry is not None and entry.output_sha256 != _file_sha256(path):
            blockers.append(f"{what}: provenance output_sha256 is not the sha256 of {path.name}")
        provenance = None if entry is None else entry.provenance
        blockers += _provenance_blockers(
            what, provenance, inputs.build, (inputs.environment.value,)
        )
    return blockers


def _drill_blockers(
    drills: Sequence[DrillRun] | None, build: Build, environment: Environment
) -> list[str]:
    if drills is None:
        return ["failure drills: not run (run them, then pass --drills)"]
    if not drills:
        return ["failure drills: the drills file lists none"]
    blockers: list[str] = []
    for drill in drills:
        what = f"drill {drill.name}"
        if drill.outcome == Outcome.FAILED:
            blockers.append(f"{what} failed")
        sources: tuple[str, ...] = (environment.value,)
        source = None if drill.provenance is None else drill.provenance.source_environment
        if environment == Environment.PRODUCTION and source == Environment.STAGING:
            # Same-build staging evidence: only for an approved destructive drill.
            sources += (Environment.STAGING.value,)
            if not drill.stands_in_from_staging(environment):
                blockers.append(
                    f"{what}: staging evidence counts for production only for a destructive "
                    "drill with a staging_approval"
                )
        blockers += _provenance_blockers(what, drill.provenance, build, sources)
    return blockers


def _smoke_check_blockers(
    checks: Sequence[SmokeCheck] | None, build: Build, environment: Environment
) -> list[str]:
    # Required for production; a staging report checks them when given.
    if checks is None:
        if environment == Environment.PRODUCTION:
            return ["production smoke checks: not run (run them, then pass --smoke-checks)"]
        return []
    if not checks:
        return ["smoke checks: the smoke checks file lists none"]
    blockers: list[str] = []
    for check in checks:
        what = f"smoke check {check.name}"
        if check.outcome == Outcome.FAILED:
            blockers.append(f"{what} failed")
        blockers += _provenance_blockers(what, check.provenance, build, (environment.value,))
    return blockers


def _open_items(evals: Sequence[EvalRun]) -> list[str]:
    items = [
        f"{run.name}: no pass mark defined by the script; signers judge the numbers"
        for run in evals
        if run.outcome == Outcome.REPORTED
    ]
    items += [
        f"{run.name}: labelled by {run.metrics['labelled by']!r}"
        for run in evals
        if "labelled by" in run.metrics
    ]
    return items


def report_json(report: Report) -> str:
    return json.dumps(_plain(report), indent=2, allow_nan=False) + "\n"


def report_markdown(report: Report) -> str:
    lines = [
        f"# Release readiness: {report.environment}, build {report.build.name}",
        "",
        f"**Release ready: {'YES' if report.ready else 'NO'}**",
        "",
        "| | |",
        "|---|---|",
        f"| Environment | {report.environment} |",
        f"| Git commit | `{report.build.commit}` |",
        f"| API image digest | `{report.build.image_digest}` |",
        f"| Generated | {report.generated_at.isoformat(timespec='seconds')} |",
        f"| Report schema | {report.schema} |",
        "",
        "## Blockers",
        "",
        *(_bullets(report.blockers) or ["None."]),
        "",
        "## Open items",
        "",
        *(_bullets(report.open_items) or ["None."]),
        "",
        "## Sign-offs",
        "",
        "| Role | Signer | Decision | Date | Build | Evidence | Note |",
        "|---|---|---|---|---|---|---|",
        *(_signoff_row(record) for record in report.signoffs),
        "",
    ]
    lines += _suite_lines(report.suites)
    lines += _eval_lines(report.evals)
    lines += _drill_lines(report.drills, report.environment)
    lines += _smoke_check_lines(report.smoke_checks)
    lines += _deployment_lines(report.deployment, report.policy_bundle)
    return "\n".join(lines) + "\n"


def _signoff_row(record: SignOff) -> str:
    signer = record.signer or "TBD"
    if record.signer is not None and not record.signer_confirmed:
        signer += " (to confirm)"
    note = record.note
    if record.evidence_from:
        note += f" Evidence from: {', '.join(record.evidence_from)}."
    return _row(
        record.role,
        signer,
        record.decision,
        record.decision_date or "-",
        record.build.name if record.build else "-",
        record.evidence or "-",
        note,
    )


def _suite_lines(suites: Sequence[Suite]) -> list[str]:
    lines = ["## Test suites", ""]
    if not suites:
        return [*lines, "No test results given.", ""]
    lines += [
        "| Suite | Run | Tests | Passed | Failed | Errors | Skipped | Result | Provenance |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    lines += [
        _row(
            s.name,
            s.label,
            s.tests,
            s.passed,
            s.failed,
            s.errors,
            s.skipped,
            s.outcome,
            _provenance_text(s.provenance),
        )
        for s in suites
    ]
    for suite in suites:
        if suite.failing:
            lines += ["", f"Failing in {suite.name}:", *_bullets(f"`{n}`" for n in suite.failing)]
    return [*lines, ""]


def _eval_lines(evals: Sequence[EvalRun]) -> list[str]:
    lines = ["## Evaluations", ""]
    for run in evals:
        lines += [f"### {run.name}", "", f"- Result: {run.outcome}", f"- Run: {run.label}"]
        lines.append(f"- Threshold: {run.threshold or 'none defined by the script'}")
        if run.source:
            lines.append(f"- Source: `{run.source}`")
            lines.append(f"- Provenance: {_provenance_text(run.provenance)}")
        lines += [f"- {key}: {value}" for key, value in run.metrics.items()]
        lines.append("")
    return lines


def _drill_lines(drills: Sequence[DrillRun] | None, environment: Environment) -> list[str]:
    lines = ["## Failure drills", ""]
    if not drills:
        return [*lines, "Not run.", ""]
    lines += [
        "| Drill | Result | Run on | Provenance | Source | Providers | Evidence | Note |",
        "|---|---|---|---|---|---|---|---|",
    ]
    lines += [
        _row(
            d.name,
            d.outcome,
            d.run_on,
            _provenance_text(d.provenance),
            _drill_source(d, environment),
            d.provider_mode,
            d.evidence,
            d.note,
        )
        for d in drills
    ]
    return [*lines, ""]


def _drill_source(drill: DrillRun, environment: Environment) -> str:
    source = None if drill.provenance is None else drill.provenance.source_environment
    approval = drill.staging_approval
    if source != Environment.STAGING or approval is None:
        return source or "-"
    if not drill.stands_in_from_staging(environment):
        return source
    return (
        f"staging, standing in for {environment} (destructive; approved by "
        f"{approval.approved_by} on {approval.approved_on}, {approval.evidence})"
    )


def _smoke_check_lines(checks: Sequence[SmokeCheck] | None) -> list[str]:
    lines = ["## Smoke checks", ""]
    if checks is None:
        return [*lines, "Not given.", ""]
    lines += [
        "| Check | Result | Run on | Provenance | Evidence | Note |",
        "|---|---|---|---|---|---|",
    ]
    lines += [
        _row(c.name, c.outcome, c.run_on, _provenance_text(c.provenance), c.evidence, c.note)
        for c in checks
    ]
    return [*lines, ""]


def _provenance_text(provenance: Provenance | None) -> str:
    # commit / image digest / source, shortened like the build name; "-" for a missing value.
    if provenance is None:
        return "none"
    commit = provenance.commit[:12] if provenance.commit else "-"
    digest = provenance.image_digest
    short = digest.removeprefix("sha256:")[:12] if digest else "-"
    return f"{commit} / {short} / {provenance.source_environment or '-'}"


def _deployment_lines(config: Deployment, bundle: PolicyBundleInfo) -> list[str]:
    source = config.values_file or "none (settings defaults only)"
    lines = [
        "## Provider modes",
        "",
        f"From the chart values: `{source}` over `values.yaml` and the settings defaults "
        f"(APP_ENV={config.app_env}).",
        "",
        "| Setting | Controls | Value | Run |",
        "|---|---|---|---|",
        *(_row(m.setting, m.controls, m.value, m.label) for m in config.providers),
        "",
        "## Pinned versions",
        "",
        "| Setting | Value | In the code's pinned list |",
        "|---|---|---|",
    ]
    for item in config.pinned:
        pinned = {True: "yes", False: "NO", None: "n/a"}[item.pinned]
        lines.append(_row(item.setting, item.value or "unset", pinned))
    lines += ["", "| Pinned in code | Version |", "|---|---|"]
    lines += [_row(name, version) for name, version in config.code_versions.items()]
    lines += [
        "",
        "## Policy bundle",
        "",
        f"- Document: `{bundle.source}`",
        f"- Bundle: {bundle.bundle_id} {bundle.bundle_version} ({bundle.status})",
        f"- Approval: {bundle.approval_status}",
        f"- Content sha256: `{bundle.content_sha256}`",
        f"- Synthetic: {'yes' if bundle.is_synthetic else 'no'}",
        "",
    ]
    return lines


def write_report(report: Report, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"release-{report.environment}-{report.build.name}"
    markdown = out_dir / f"{stem}.md"
    data = out_dir / f"{stem}.json"
    _write_atomic(markdown, report_markdown(report))
    _write_atomic(data, report_json(report))
    return markdown, data


# ---- helpers -----------------------------------------------------------------------------------


def _read(path: Path) -> str:
    try:
        _check_size(path)
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ReportInputError([f"{path.name}: cannot read ({type(error).__name__})"]) from None


def _file_sha256(path: Path) -> str:
    # Of the bytes on disk, as `sha256sum` prints it.
    try:
        _check_size(path)
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise ReportInputError([f"{path.name}: cannot read ({type(error).__name__})"]) from None


def _check_size(path: Path) -> None:
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ReportInputError([f"{path.name}: larger than {MAX_INPUT_BYTES} bytes"])


def _load[T](adapter: TypeAdapter[T], path: Path) -> T:
    text = _read(path)
    try:
        return adapter.validate_json(text)
    except ValidationError as error:
        raise ReportInputError([f"{path.name}: {_errors(error)}"]) from None


def _errors(error: ValidationError) -> str:
    # Locations and messages only: pydantic's default text echoes the input values.
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()
    )


def _ratio(ratio: _RetrievalRatio) -> str:
    if ratio.expected == 0:
        return "n/a (0/0)"
    return f"{ratio.found / ratio.expected:.0%} ({ratio.found}/{ratio.expected})"


def _bullets(items: Iterable[str]) -> list[str]:
    # Recorded values can carry a line break; keep each item on its bullet.
    return [f"- {' '.join(item.splitlines())}" for item in items]


def _row(*cells: object) -> str:
    # One Markdown table row: a "|" or line break inside a value would break the table.
    text = (str(cell).replace("|", "\\|").replace("\n", " ") for cell in cells)
    return f"| {' | '.join(text)} |"


def _plain(value: object) -> object:
    # JSON-ready copy of the report: dataclasses, models, enums, dates.
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _plain(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _write_atomic(path: Path, text: str) -> None:
    descriptor, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(scratch, path)
    except BaseException:
        Path(scratch).unlink(missing_ok=True)
        raise


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--environment", required=True, choices=[e.value for e in Environment])
    parser.add_argument("--junit", type=Path, action="append", default=[])
    parser.add_argument("--eval-retrieval", type=Path)
    parser.add_argument("--eval-judge", type=Path)
    parser.add_argument("--eval-image", type=Path)
    parser.add_argument("--eval-provenance", type=Path)
    parser.add_argument("--drills", type=Path)
    parser.add_argument("--smoke-checks", type=Path)
    parser.add_argument("--signoffs", type=Path, default=DEFAULT_SIGNOFFS)
    parser.add_argument("--chart", type=Path, default=DEFAULT_CHART)
    parser.add_argument("--policy-bundle", type=Path, default=DEFAULT_POLICY_BUNDLE)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--require-ready", action="store_true", help="exit 1 when the release is not ready"
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        inputs = Inputs(
            build=Build(commit=args.commit, image_digest=args.image_digest),
            environment=Environment(args.environment),
            signoffs=args.signoffs,
            junit=tuple(args.junit),
            eval_retrieval=args.eval_retrieval,
            eval_judge=args.eval_judge,
            eval_image=args.eval_image,
            eval_provenance=args.eval_provenance,
            drills=args.drills,
            smoke_checks=args.smoke_checks,
            chart=args.chart,
            policy_bundle=args.policy_bundle,
        )
        report = build_report(inputs, datetime.now(tz=UTC))
    except ValidationError as error:
        print(f"Invalid build: {_errors(error)}")
        return EXIT_INVALID
    except ReportInputError as error:
        print("No report written:")
        print("\n".join(f"- {problem}" for problem in error.problems))
        return EXIT_INVALID
    markdown, data = write_report(report, args.out_dir)
    print(f"Release ready: {'YES' if report.ready else 'NO'}")
    print(f"Wrote {markdown} and {data}")
    if args.require_ready and not report.ready:
        return EXIT_NOT_READY
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
