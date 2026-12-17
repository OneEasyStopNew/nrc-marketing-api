"""Import a policy bundle document (nrc.policy-bundle/0.2, v1.0) into one DRAFT policy bundle.

Usage (runs as the database owner, MIGRATION_DATABASE_URL):
    uv run python -m scripts.import_policy_bundle --tenant-id <uuid> --bundle-id <uuid> \
        [--file scripts/data/nrc-ipb-bundle-v1.0.json]

Create the DRAFT bundle first (POST /policy-bundles). The import is lossless: the whole document
is stored on the bundle with its content_sha256, and each rule's own record on its rule row, so
export_policy_bundle() gives the document back. It refuses a document whose content_sha256 or any
quotation's text_sha256 does not match (edited after hashing).

What becomes runtime graph (the rest stays in the stored document):
- Rules of the stages validation runs (context, validation, correction) that are enabled in NRC:
  a RULE node and rule row each, PROPOSED unless the rule's approval is APPROVED.
- Each source quotation: a clause of one source for the document (its sha256 is the quotation's)
  and a CLAUSE node the rule is supported_by. A rule's `interpretation` text is an INTERPRETATION
  node it is supported_by (reviewed by the policy owner). A runtime rule with neither is refused:
  no provenance is made up here.
- check.prohibited_phrases_by_language: PROHIBITED_PHRASE wordings per language (English also on
  the rule row) for the rules whose method is lexical or irb_flag; the other lists stay in the
  stored record.
- check.method irb_flag (IRB-01, NRC-4 and NRC-67): a term hit raises the run's "Needs IRB" flag and
  is never a rule result, so the rule must be advisory (not mandatory, on_violation ADVISORY) and
  carries a term list in every enabled language. applicability.study_ids scopes a rule to studies.
- applicability.channel and required_study_fact become the rule node's conditions;
  outcome_policy.on_violation is stored as the rule's violation_outcome.
- Spanish wordings are written too, so approving the bundle needs POLICY_SUPPORTED_LANGUAGES=en,es
  (API and policy worker): with `en` only, approve reports UNSUPPORTED_LANGUAGE for each of them.
- Exceptions (except REJECTED): EXCEPTION nodes behind except_when, reviewed as their status.
- required_post_wording: a STUDY_APPROVED_WORDING pointer to the study snapshot (no text).
Reviewer-gate and publish-readiness rules (approvals, channel publishing) are enforced outside
validation, so they are not graph rules. Study predicates, outcome policy and channel readiness
are read from the stored records (NRC-5, NRC-7).
"""

import argparse
import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import PolicyBundle, PolicyRuleRecord, PolicyRuleWording
from app.models.enums import (
    CHECK_NAME_NOT_ALLOWED,
    BundleLifecycleState,
    CheckName,
    CheckType,
    Gate,
    PolicyEdgeType,
    PolicyLanguage,
    PolicyNodeType,
    ProposalOrigin,
    ReviewState,
    Severity,
    StudyWordingSource,
    ValidationInputKind,
    ViolationOutcome,
    WordingKind,
    check_name_fits,
)
from app.models.policy_graph import NODE_KEY_PATTERN, PROHIBITED_PHRASE_MAX_CHARS, RULE_ID_PATTERN
from scripts.import_policy_graph import (
    ClauseImport,
    EdgeImport,
    ImportResult,
    Network,
    NodeImport,
    PolicyGraphImport,
    PolicyGraphImportError,
    RuleImport,
    SourceImport,
    import_policy_graph,
)

BUNDLE_V1_PATH: Final = Path(__file__).resolve().parent / "data" / "nrc-ipb-bundle-v1.0.json"
# The next bundle version (v1.0 plus IRB-01); v1.0 itself is not edited once imported or activated.
BUNDLE_V1_1_PATH: Final = Path(__file__).resolve().parent / "data" / "nrc-ipb-bundle-v1.1.0.json"
# The go-live version: v1.1.0 plus the video input on the rules a video is checked against (D-20).
BUNDLE_V1_2_PATH: Final = Path(__file__).resolve().parent / "data" / "nrc-ipb-bundle-v1.2.0.json"
SCHEMA_VERSION: Final = "nrc.policy-bundle/0.2"
# The stages that run inside validation and correction; reviewer_gate and publish_readiness run at
# approval and publishing time, outside the validation graph.
RUNTIME_STAGES: Final = frozenset({"context", "validation", "correction"})
# check.inputs → what the validation request carries. Inputs that are context (study_snapshot,
# post.language, correction) don't restrict the input kind.
# A rule on "text" also runs on the words inside the image (the same words, a different place).
_INPUT_KINDS: Final[dict[str, tuple[ValidationInputKind, ...]]] = {
    "brief": (ValidationInputKind.BRIEF,),
    "text": (ValidationInputKind.TEXT, ValidationInputKind.IMAGE_TEXT),
    # The caption alone (FACT-02), not the words rendered in an image.
    "caption": (ValidationInputKind.TEXT,),
    "image": (ValidationInputKind.IMAGE,),
    "image_ocr": (ValidationInputKind.IMAGE,),
    # The whole video (NRC-9): its speech, on-screen text and frames, read by the video job.
    "video": (ValidationInputKind.VIDEO,),
}
# Inputs validation can't take: a rule only for these must not turn into "every input". Caption
# files are not read; the video job reads the speech itself.
_UNSUPPORTED_INPUTS: Final = frozenset({"video_captions"})
# Inputs that are context rather than something the request carries: they don't restrict the kind.
# Any other word is refused, so a typo can't turn into a rule that runs on every input.
_CONTEXT_INPUTS: Final = frozenset(
    {
        "study_snapshot",
        "study_snapshot.approved_languages",
        "study_snapshot.required_disclosures",
        "post.language",
        "correction",
        "nrc12.approval",
        "publish_request",
        "targeting",
    }
)
_SECTION_MAX: Final = 200
# As many as the rule editor's `Applicability.study_ids` takes.
MAX_RULE_STUDY_IDS: Final = 100
IRB_FLAG_METHOD: Final = "irb_flag"
# The document's names for the study snapshot fields that hold approved wording, and the
# StudyFacts fields (with their approval records, NRC-2) they are stored as. The stored document
# keeps the v0.3 names, so the export gives them back unchanged.
STUDY_SOURCES: Final[Mapping[str, StudyWordingSource]] = {
    "study_snapshot.required_disclosures": StudyWordingSource.REQUIRED_DISCLOSURES,
    "study_snapshot.approved_phrases": StudyWordingSource.APPROVED_CLAIMS,
}
# v1.0 is about 190 KB; a document 25 times that is not a policy bundle.
MAX_DOCUMENT_BYTES: Final = 5 * 1024 * 1024


class _Doc(BaseModel):
    # Only what the mapping reads is validated here; the whole document is stored as given.
    model_config = ConfigDict(extra="ignore", frozen=True)


class _Quotation(_Doc):
    source_ref: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    text: str = Field(min_length=1)
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _Exception(_Doc):
    exception_id: str = Field(max_length=80, pattern=NODE_KEY_PATTERN)
    text: str = Field(min_length=1)
    status: Literal["PROPOSED", "APPROVED", "REJECTED"]


class _PostWording(_Doc):
    source: Literal["study_snapshot.required_disclosures", "study_snapshot.approved_phrases"]


class _Check(_Doc):
    method: str = Field(min_length=1)
    # The computed check the rule runs (NRC-7, from bundle 1.2.1); a name the code does not have
    # is refused at import, so a rule never reaches validation with an unknown check.
    check_name: CheckName | None = None
    inputs: list[str] = Field(default_factory=list)
    prohibited_phrases_by_language: dict[Literal["en", "es"], list[str]] = Field(
        default_factory=dict
    )


class _Applicability(_Doc):
    channel: list[str] = Field(default_factory=list)
    required_study_fact: str | None = Field(default=None, max_length=64)
    # A rule for one study or a few (an IRB rule of a sponsor): typed, so a typo is refused.
    study_ids: list[UUID] = Field(default_factory=list, max_length=MAX_RULE_STUDY_IDS)


class _OutcomePolicy(_Doc):
    mandatory: bool
    on_violation: ViolationOutcome


class _Approval(_Doc):
    status: Literal["PENDING", "APPROVED", "REJECTED"]


class _Rule(_Doc):
    rule_id: str = Field(pattern=RULE_ID_PATTERN)
    rule_version: int = Field(ge=1)
    stage: Literal["context", "validation", "correction", "reviewer_gate", "publish_readiness"]
    gate: Gate
    severity: Severity
    title: str = Field(min_length=1, max_length=200)
    requirement: str = Field(min_length=1, max_length=1000)
    check: _Check
    applicability: _Applicability
    interpretation: str | None = Field(default=None, min_length=1)
    legacy_ids: list[str] = Field(default_factory=list)
    outcome_policy: _OutcomePolicy
    source_quotations: list[_Quotation]
    required_post_wording: _PostWording | None
    exceptions: list[_Exception]
    approval: _Approval
    enabled_in_nrc: bool


class _Meta(_Doc):
    bundle_id: str = Field(min_length=1)
    bundle_version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    is_synthetic: bool
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _Scope(_Doc):
    # Quotations and interpretations are English; each language listed here gets a wording row
    # per language (study wording pointer, term lists).
    enabled_languages: list[Literal["en", "es"]] = Field(min_length=1)
    enabled_channels: list[str] = Field(min_length=1)


class PolicyBundleDocument(_Doc):
    schema_version: Literal["nrc.policy-bundle/0.2"]
    bundle: _Meta
    scope: _Scope
    rules: list[_Rule] = Field(min_length=1)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_sha256(document: dict[str, Any]) -> str:
    # The deliverable's definition: canonical JSON of every top-level key except "bundle".
    body = {key: value for key, value in document.items() if key != "bundle"}
    return _sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def verify_document(document: dict[str, Any]) -> PolicyBundleDocument:
    # Validate what the import reads and every checksum; raises PolicyGraphImportError.
    try:
        parsed = PolicyBundleDocument.model_validate(document)
    except ValidationError as error:
        raise PolicyGraphImportError(f"Not a {SCHEMA_VERSION} bundle: {error}") from None
    if content_sha256(document) != parsed.bundle.content_sha256:
        raise PolicyGraphImportError("content_sha256 does not match: edited after hashing.")
    for rule in parsed.rules:
        for quote in rule.source_quotations:
            if _sha256(quote.text) != quote.text_sha256:
                raise PolicyGraphImportError(f"{rule.rule_id}: a quotation's text_sha256 differs.")
    ids = [rule.rule_id for rule in parsed.rules]
    legacy = [old for rule in parsed.rules for old in rule.legacy_ids]
    if clash := sorted((set(ids) & set(legacy)) | {x for x in legacy if legacy.count(x) > 1}):
        raise PolicyGraphImportError(f"legacy_ids collide with other ids: {', '.join(clash)}.")
    return parsed


def runtime_rules(parsed: PolicyBundleDocument) -> list[_Rule]:
    return [
        rule
        for rule in parsed.rules
        if rule.stage in RUNTIME_STAGES
        and rule.enabled_in_nrc
        and rule.approval.status != "REJECTED"
    ]


def quotation_ref(rule_id: str, index: int) -> str:
    # Same id as the reference contract's graph mapping (build_graph): <rule_id>-Q<n>.
    return f"{rule_id}-Q{index + 1}"


def _irb_flag_type(rule: _Rule) -> CheckType:
    # The flag is raised beside the run's outcome, so the rule can neither fail nor block anything.
    if rule.outcome_policy.mandatory:
        raise PolicyGraphImportError(f"{rule.rule_id}: an irb_flag rule is not mandatory.")
    if rule.outcome_policy.on_violation is not ViolationOutcome.ADVISORY:
        raise PolicyGraphImportError(f"{rule.rule_id}: an irb_flag rule's outcome is ADVISORY.")
    return CheckType.IRB_FLAG


def _check_name(rule: _Rule) -> CheckName | None:
    check_type = _check_type(rule)
    if not check_name_fits(check_type, rule.check.check_name):
        message = CHECK_NAME_NOT_ALLOWED.format(check_type=check_type.value)
        raise PolicyGraphImportError(f"{rule.rule_id}: {message}")
    return rule.check.check_name


def _check_type(rule: _Rule) -> CheckType:
    parts = set(rule.check.method.split("+"))
    if IRB_FLAG_METHOD in parts:
        if parts != {IRB_FLAG_METHOD}:
            raise PolicyGraphImportError(
                f"{rule.rule_id}: unknown check method {rule.check.method!r}."
            )
        return _irb_flag_type(rule)
    if "manual_attestation" in parts:
        return CheckType.MANUAL_ATTESTATION
    if any(part.startswith("semantic") for part in parts):
        return CheckType.SEMANTIC
    if parts <= {"deterministic", "lexical", "lexical_trigger"}:
        return CheckType.DETERMINISTIC
    raise PolicyGraphImportError(f"{rule.rule_id}: unknown check method {rule.check.method!r}.")


def _input_kinds(rule: _Rule) -> list[ValidationInputKind]:
    kinds = list(
        dict.fromkeys(
            kind for i in rule.check.inputs if i in _INPUT_KINDS for kind in _INPUT_KINDS[i]
        )
    )
    if not kinds and _UNSUPPORTED_INPUTS & set(rule.check.inputs):
        raise PolicyGraphImportError(f"{rule.rule_id}: applies only to inputs not supported yet.")
    unknown = set(rule.check.inputs) - _INPUT_KINDS.keys() - _CONTEXT_INPUTS - _UNSUPPORTED_INPUTS
    if unknown:
        raise PolicyGraphImportError(f"{rule.rule_id}: unknown input {sorted(unknown)}.")
    return kinds


def _phrases(rule: _Rule, languages: Sequence[str]) -> dict[str, list[str]]:
    # The rule's term list per enabled language; only lexical and irb_flag rules carry them.
    if not {"lexical", "lexical_trigger", IRB_FLAG_METHOD} & set(rule.check.method.split("+")):
        return {}
    by_language = {
        str(key): value for key, value in rule.check.prohibited_phrases_by_language.items()
    }
    out: dict[str, list[str]] = {}
    for language in languages:
        phrases = [phrase.strip() for phrase in by_language.get(language, [])]
        if not phrases:
            raise PolicyGraphImportError(
                f"{rule.rule_id}: lexical rule without a term list for {language}."
            )
        if not all(phrases) or any(len(p) > PROHIBITED_PHRASE_MAX_CHARS for p in phrases):
            raise PolicyGraphImportError(
                f"{rule.rule_id}: a {language} term is blank or over "
                f"{PROHIBITED_PHRASE_MAX_CHARS} characters."
            )
        out[language] = phrases
    return out


def to_graph(parsed: PolicyBundleDocument) -> PolicyGraphImport:
    # The runtime part of the document in the graph-import format (see the module docstring).
    rules = runtime_rules(parsed)
    clauses = [
        ClauseImport(
            clause_ref=quotation_ref(rule.rule_id, i),
            # Display only; the full locator stays in the stored document.
            section=f"{quote.source_ref} {quote.locator}"[:_SECTION_MAX],
            text=quote.text,
        )
        for rule in rules
        for i, quote in enumerate(rule.source_quotations)
    ]
    if not clauses:
        raise PolicyGraphImportError("No runtime rule quotes a source.")
    meta = parsed.bundle
    languages = list(parsed.scope.enabled_languages)
    nodes: list[NodeImport] = []
    edges: list[EdgeImport] = []
    for rule in rules:
        approved = rule.approval.status == "APPROVED"
        if not rule.source_quotations and rule.interpretation is None:
            raise PolicyGraphImportError(
                f"{rule.rule_id}: neither a source quotation nor an interpretation."
            )
        if unknown := set(rule.applicability.channel) - {n.value for n in Network}:
            raise PolicyGraphImportError(
                f"{rule.rule_id}: channel {sorted(unknown)} is not one the import knows."
            )
        if unknown := set(rule.applicability.channel) - set(parsed.scope.enabled_channels):
            raise PolicyGraphImportError(
                f"{rule.rule_id}: unknown channel {sorted(unknown)} (not enabled)."
            )
        nodes.append(
            NodeImport(
                node_key=rule.rule_id,
                node_type=PolicyNodeType.RULE,
                text=rule.requirement,
                approved=approved,
                input_kinds=_input_kinds(rule),
                channels=rule.applicability.channel,
                required_study_fact=rule.applicability.required_study_fact,
                study_ids=rule.applicability.study_ids,
            )
        )
        if rule.interpretation is not None:
            note_key = f"{rule.rule_id}-I1"
            nodes.append(
                NodeImport(
                    node_key=note_key,
                    node_type=PolicyNodeType.INTERPRETATION,
                    text=rule.interpretation,
                    # Never pre-approved: the policy owner approves the meaning (D-16).
                    approved=False,
                )
            )
            edges.append(
                EdgeImport(
                    edge_type=PolicyEdgeType.SUPPORTED_BY,
                    from_node_key=rule.rule_id,
                    to_node_key=note_key,
                    approved=False,
                    provenance_note=f"Interpretation of {rule.rule_id} in "
                    f"{meta.bundle_id} {meta.bundle_version}.",
                )
            )
        for i, quote in enumerate(rule.source_quotations):
            ref = quotation_ref(rule.rule_id, i)
            nodes.append(
                NodeImport(
                    node_key=ref,
                    node_type=PolicyNodeType.CLAUSE,
                    text=quote.text,
                    clause_ref=ref,
                    approved=approved,
                )
            )
            edges.append(
                EdgeImport(
                    edge_type=PolicyEdgeType.SUPPORTED_BY,
                    from_node_key=rule.rule_id,
                    to_node_key=ref,
                    approved=approved,
                    provenance_clause_ref=ref,
                )
            )
        for exception in rule.exceptions:
            if exception.status == "REJECTED":
                continue
            exception_approved = exception.status == "APPROVED"
            nodes.append(
                NodeImport(
                    node_key=exception.exception_id,
                    node_type=PolicyNodeType.EXCEPTION,
                    text=exception.text,
                    approved=exception_approved,
                )
            )
            edges.append(
                EdgeImport(
                    edge_type=PolicyEdgeType.EXCEPT_WHEN,
                    from_node_key=rule.rule_id,
                    to_node_key=exception.exception_id,
                    approved=exception_approved,
                    provenance_note=f"Exception {exception.exception_id} of {rule.rule_id} in "
                    f"{meta.bundle_id} {meta.bundle_version}.",
                )
            )
    return PolicyGraphImport(
        source=SourceImport(
            title=f"{meta.bundle_id} {meta.bundle_version}: source quotations",
            source_ref=f"{meta.bundle_id}@{meta.bundle_version}",
            is_synthetic=meta.is_synthetic,
            clauses=clauses,
        ),
        nodes=nodes,
        rules=[
            RuleImport(
                node_key=rule.rule_id,
                rule_id=rule.rule_id,
                rule_version=rule.rule_version,
                title=rule.title,
                requirement=rule.requirement,
                gate=rule.gate,
                severity=rule.severity,
                mandatory=rule.outcome_policy.mandatory,
                check_type=_check_type(rule),
                check_name=_check_name(rule),
                violation_outcome=rule.outcome_policy.on_violation,
                prohibited_phrases=_phrases(rule, languages).get("en", []),
            )
            for rule in rules
        ],
        edges=edges,
    )


async def import_policy_bundle(
    db: AsyncSession, tenant_id: UUID, bundle_id: UUID, document: dict[str, Any]
) -> ImportResult:
    """Import into a DRAFT bundle in the caller's transaction (tenant already bound).

    Writes nothing on a checksum mismatch, a bundle that is not a DRAFT, or one that already
    holds another graph or document. The same document again is a no-op (skipped).
    """
    parsed = verify_document(document)
    bundle = await db.scalar(
        select(PolicyBundle).where(
            PolicyBundle.tenant_id == tenant_id, PolicyBundle.id == bundle_id
        )
    )
    if bundle is None:
        raise PolicyGraphImportError(f"Policy bundle {bundle_id} not found for this tenant.")
    if bundle.contract_sha256 is not None:
        if bundle.contract_sha256 != parsed.bundle.content_sha256:
            raise PolicyGraphImportError(f"Policy bundle {bundle_id} holds another document.")
        return ImportResult(skipped=True)
    if bundle.lifecycle_state is not BundleLifecycleState.DRAFT:
        raise PolicyGraphImportError(
            f"Policy bundle {bundle_id} is {bundle.lifecycle_state.value}; import into a DRAFT."
        )
    rules = runtime_rules(parsed)
    result = await import_policy_graph(db, tenant_id, bundle_id, to_graph(parsed))
    if result.skipped:
        raise PolicyGraphImportError(f"Policy bundle {bundle_id} already has a graph.")
    rule_rows = {
        rule_id: row_id
        for rule_id, row_id in await db.execute(
            select(PolicyRuleRecord.rule_id, PolicyRuleRecord.id).where(
                PolicyRuleRecord.tenant_id == tenant_id,
                PolicyRuleRecord.policy_bundle_id == bundle_id,
            )
        )
    }
    records = {str(record["rule_id"]): record for record in document["rules"]}
    for rule in rules:
        await db.execute(
            update(PolicyRuleRecord)
            .where(PolicyRuleRecord.id == rule_rows[rule.rule_id])
            .values(contract=records[rule.rule_id])
        )
    languages = list(parsed.scope.enabled_languages)

    def wording(rule: _Rule, language: str, kind: WordingKind, text: str) -> PolicyRuleWording:
        return PolicyRuleWording(
            tenant_id=tenant_id,
            policy_bundle_id=bundle_id,
            policy_rule_id=rule_rows[rule.rule_id],
            language=PolicyLanguage(language),
            kind=kind,
            text=text,
            origin=ProposalOrigin.IMPORT,
            review_state=ReviewState.PROPOSED,
        )

    # Study wording pointers: one per enabled language. Term lists: English is already written with
    # the graph (rule row and wordings); the other languages are wordings only.
    db.add_all(
        wording(
            rule,
            language,
            WordingKind.STUDY_APPROVED_WORDING,
            STUDY_SOURCES[rule.required_post_wording.source].value,
        )
        for rule in rules
        if rule.required_post_wording is not None
        for language in languages
    )
    db.add_all(
        wording(rule, language, WordingKind.PROHIBITED_PHRASE, phrase)
        for rule in rules
        for language, phrases in _phrases(rule, languages).items()
        if language != "en"
        for phrase in dict.fromkeys(phrases)
    )
    bundle.contract_document = document
    bundle.contract_sha256 = parsed.bundle.content_sha256
    await db.flush()
    return result


async def export_policy_bundle(
    db: AsyncSession, tenant_id: UUID, bundle_id: UUID
) -> dict[str, Any]:
    # The imported document, checked against the stored content_sha256 before it is returned.
    row = (
        await db.execute(
            select(PolicyBundle.contract_document, PolicyBundle.contract_sha256).where(
                PolicyBundle.tenant_id == tenant_id, PolicyBundle.id == bundle_id
            )
        )
    ).first()
    if row is None or row.contract_document is None:
        raise PolicyGraphImportError(f"Policy bundle {bundle_id} has no imported document.")
    document: dict[str, Any] = dict(row.contract_document)
    if content_sha256(document) != row.contract_sha256:
        raise PolicyGraphImportError(f"Policy bundle {bundle_id}: stored document changed.")
    return document


def load_document(path: Path, *, max_bytes: int = MAX_DOCUMENT_BYTES) -> dict[str, Any]:
    # Strict on purpose: with plain json.loads a repeated key (a second "approval") silently wins
    # and the checksum, computed from the parsed document, still matches.
    if path.stat().st_size > max_bytes:
        raise PolicyGraphImportError(f"A bundle document is at most {max_bytes} bytes.")
    try:
        document = json.loads(
            path.read_bytes().decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_no_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PolicyGraphImportError(f"A bundle document is UTF-8 JSON: {error}") from None
    if not isinstance(document, dict):
        raise PolicyGraphImportError("A bundle document is a JSON object.")
    return document


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if duplicates := sorted({key for key in keys if keys.count(key) > 1}):
        raise PolicyGraphImportError(f"Repeated keys in one object: {', '.join(duplicates)}.")
    return dict(pairs)


def _no_constant(name: str) -> Any:
    raise PolicyGraphImportError(f"{name} is not a JSON number.")


async def _run(tenant_id: UUID, bundle_id: UUID, document: dict[str, Any]) -> ImportResult:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            await bind_tenant(db, tenant_id)
            result = await import_policy_bundle(db, tenant_id, bundle_id, document)
            await db.commit()
    finally:
        await engine.dispose()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--bundle-id", type=UUID, required=True)
    parser.add_argument("--file", type=Path, default=BUNDLE_V1_PATH, help="bundle document JSON")
    args = parser.parse_args()
    result = asyncio.run(_run(args.tenant_id, args.bundle_id, load_document(args.file)))
    print(
        json.dumps(
            {"tenant_id": str(args.tenant_id), "policy_bundle_id": str(args.bundle_id)}
            | asdict(result),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
