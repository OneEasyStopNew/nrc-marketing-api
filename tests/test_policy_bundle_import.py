# Importing the policy bundle document (v1.0) into a DRAFT bundle: lossless storage,
# the runtime graph it maps to, agreement with the reference contract (tests/nrc_policy_ref), and
# the guards (checksums, DRAFT only, one document per bundle). Real Postgres; synthetic tenants.

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models import (
    PolicyBundle,
    PolicyEdge,
    PolicyNode,
    PolicyRuleRecord,
    PolicyRuleWording,
    PolicySourceClause,
)
from app.models.enums import (
    BundleLifecycleState,
    CheckCode,
    CheckName,
    CheckType,
    PolicyEdgeType,
    PolicyLanguage,
    PolicyNodeType,
    ProposalOrigin,
    ReviewState,
    ViolationOutcome,
    WordingKind,
)
from app.services.policy_checks import load_snapshot, run_checks
from scripts.import_policy_bundle import (
    BUNDLE_V1_1_PATH,
    BUNDLE_V1_2_PATH,
    BUNDLE_V1_PATH,
    STUDY_SOURCES,
    content_sha256,
    export_policy_bundle,
    import_policy_bundle,
    load_document,
    runtime_rules,
    verify_document,
)
from scripts.import_policy_graph import PolicyGraphImportError
from tests.conftest import World, add_policy_bundle, as_tenant_owner, owner_session
from tests.nrc_policy_ref.contract import build_graph, load_bundle
from tests.nrc_policy_ref.contract import content_sha256 as reference_sha256

V03_PATH = BUNDLE_V1_PATH.with_name("nrc-ipb-candidate-bundle-v0.3.json")
DOCUMENT = load_document(BUNDLE_V1_PATH)
DOCUMENT_V1_1 = load_document(BUNDLE_V1_1_PATH)
DOCUMENT_V1_2 = load_document(BUNDLE_V1_2_PATH)
RUNTIME = {rule.rule_id for rule in runtime_rules(verify_document(DOCUMENT))}
UNQUOTED = {
    rule["rule_id"]
    for rule in DOCUMENT["rules"]
    if rule["rule_id"] in RUNTIME and not rule["source_quotations"]
}


def rule_of(document: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return next(rule for rule in document["rules"] if rule["rule_id"] == rule_id)


@pytest.fixture
def seed_graph() -> bool:
    # Tenant A's bundles start without NRC-5's synthetic graph.
    return False


@pytest.fixture
async def draft(connection: AsyncConnection, world: World) -> UUID:
    async with as_tenant_owner(connection, world.a.tenant_id):
        return await add_policy_bundle(
            connection, world.a.tenant_id, 50, BundleLifecycleState.DRAFT
        )


def canonical(document: dict[str, Any]) -> str:
    return json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def rehashed(document: dict[str, Any]) -> dict[str, Any]:
    # An edited document with a fresh content_sha256, so the edit itself is what gets refused.
    document["bundle"]["content_sha256"] = content_sha256(document)
    return document


async def run_import(
    connection: AsyncConnection, world: World, bundle_id: UUID, document: dict[str, Any]
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        await import_policy_bundle(db, world.a.tenant_id, bundle_id, document)


async def count(db: AsyncSession, model: Any, bundle_id: UUID) -> int:
    return int(
        await db.scalar(
            select(func.count()).select_from(model).where(model.policy_bundle_id == bundle_id)
        )
        or 0
    )


async def test_the_runtime_rules_become_a_proposed_graph(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))

    async with owner_session(connection, world.a.tenant_id) as db:
        rules = (
            await db.scalars(
                select(PolicyRuleRecord).where(PolicyRuleRecord.policy_bundle_id == draft)
            )
        ).all()
        nodes = (
            await db.scalars(select(PolicyNode).where(PolicyNode.policy_bundle_id == draft))
        ).all()
        edges = (
            await db.scalars(select(PolicyEdge).where(PolicyEdge.policy_bundle_id == draft))
        ).all()

    records = {rule["rule_id"]: rule for rule in DOCUMENT["rules"]}
    assert {rule.rule_id for rule in rules} == RUNTIME
    assert len(RUNTIME) == 18
    # Each rule row keeps its own record (outcome policy, stage, study predicates) as imported.
    assert all(rule.contract == records[rule.rule_id] for rule in rules)
    assert {rule.rule_id: rule.mandatory for rule in rules} == {
        rid: records[rid]["outcome_policy"]["mandatory"] for rid in RUNTIME
    }
    # Nothing in v1.0 is approved yet: every row waits for a reviewer.
    reviews = {(node.review_state, node.origin) for node in nodes}
    reviews |= {(edge.review_state, edge.origin) for edge in edges}
    assert reviews == {(ReviewState.PROPOSED, ProposalOrigin.IMPORT)}
    image_only = next(node for node in nodes if node.node_key == "IMG-01")
    assert image_only.input_kinds == ["image"]
    # A rule on the caption also runs on the words inside the image (api#56); the claim and
    # payment rules would otherwise never run on image text.
    on_text = [node for node in nodes if "text" in node.input_kinds]
    assert on_text
    assert {node.node_key for node in on_text if "image_text" not in node.input_kinds} == {
        "FACT-02"
    }
    assert not any(
        "image_text" in node.input_kinds for node in nodes if "text" not in node.input_kinds
    )
    # FACT-02 reads the caption alone (the bundle's new `caption` input).
    assert next(node for node in nodes if node.node_key == "FACT-02").input_kinds == ["text"]
    assert not {"CH-01", "FED-01", "FED-10", "ORG-01"} & {node.node_key for node in nodes}


async def test_export_gives_back_the_document_it_imported(
    connection: AsyncConnection, world: World, draft: UUID, tmp_path: Path
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))

    async with owner_session(connection, world.a.tenant_id) as db:
        exported = await export_policy_bundle(db, world.a.tenant_id, draft)
        stored = await db.scalar(
            select(PolicyBundle.contract_sha256).where(PolicyBundle.id == draft)
        )

    assert canonical(exported) == canonical(DOCUMENT)
    assert stored == DOCUMENT["bundle"]["content_sha256"] == reference_sha256(exported)
    # The reference loader accepts the export: schema, content and quotation checksums.
    path = tmp_path / "exported.json"
    path.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
    assert load_bundle(path)["bundle"]["bundle_version"] == "1.0.0"


async def test_the_graph_agrees_with_the_reference_mapping(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))
    ref_nodes, ref_edges = build_graph(DOCUMENT, include_proposed_exceptions=True)

    async with owner_session(connection, world.a.tenant_id) as db:
        nodes = {
            node.id: node
            for node in await db.scalars(
                select(PolicyNode).where(PolicyNode.policy_bundle_id == draft)
            )
        }
        clause_sha = dict(
            (
                await db.execute(
                    select(PolicyNode.node_key, PolicySourceClause.checksum_sha256)
                    .join(PolicySourceClause, PolicySourceClause.id == PolicyNode.source_clause_id)
                    .where(PolicyNode.policy_bundle_id == draft)
                )
            ).all()
        )
        edges = (
            await db.scalars(select(PolicyEdge).where(PolicyEdge.policy_bundle_id == draft))
        ).all()
        pointers = (
            await db.execute(
                select(PolicyRuleRecord.rule_id, PolicyRuleWording.text)
                .join(PolicyRuleRecord, PolicyRuleRecord.id == PolicyRuleWording.policy_rule_id)
                .where(
                    PolicyRuleWording.policy_bundle_id == draft,
                    PolicyRuleWording.kind == WordingKind.STUDY_APPROVED_WORDING,
                )
            )
        ).all()

    def runtime(rule_id: str) -> bool:
        return rule_id in RUNTIME

    # Quotations: same ids and checksums as the reference's SourceQuotation nodes.
    assert clause_sha == {
        node["id"]: node["sha256"]
        for node in ref_nodes
        if node["type"] == "SourceQuotation" and runtime(node["id"].rsplit("-Q", 1)[0])
    }
    links = {
        (nodes[edge.from_node_id].node_key, edge.edge_type, nodes[edge.to_node_id].node_key)
        for edge in edges
    }
    assert {
        link for link in links if link[1] is PolicyEdgeType.SUPPORTED_BY and "-Q" in link[2]
    } == {
        (edge["from"], PolicyEdgeType.SUPPORTED_BY, edge["to"])
        for edge in ref_edges
        if edge["type"] == "QUOTES" and runtime(edge["from"])
    }
    assert {link for link in links if link[1] is PolicyEdgeType.EXCEPT_WHEN} == {
        (edge["from"], PolicyEdgeType.EXCEPT_WHEN, edge["to"])
        for edge in ref_edges
        if edge["type"] == "HAS_EXCEPTION" and runtime(edge["from"])
    }
    # Required post wording: a pointer to the study snapshot, never text from a source. The
    # v0.3 names become the StudyFacts fields that hold the approved texts.
    assert set(pointers) == {
        (edge["from"], STUDY_SOURCES[edge["to"]].value)
        for edge in ref_edges
        if edge["type"] == "REQUIRES_DISCLOSURE" and runtime(edge["from"])
    }
    assert {nodes[e.to_node_id].node_type for e in edges} <= {
        PolicyNodeType.CLAUSE,
        PolicyNodeType.EXCEPTION,
        PolicyNodeType.INTERPRETATION,
    }


async def test_a_rule_without_a_quotation_rests_on_its_interpretation(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    # AC1 on the real bundle: the rules that quote no source are supported by an interpretation
    # node, so approving every imported item leaves no provenance gap (only the Spanish wordings,
    # which the language setting does not accept yet, are reported).
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))
    async with owner_session(connection, world.a.tenant_id) as db:
        reviewed = {
            "review_state": ReviewState.APPROVED,
            "reviewed_by": "synthetic-reviewer",
            "reviewed_at": func.now(),
        }
        for model in (PolicyNode, PolicyEdge):
            await db.execute(
                update(model)
                .where(model.policy_bundle_id == draft)
                .values(approved=True, **reviewed)
            )
        await db.execute(
            update(PolicyRuleWording)
            .where(PolicyRuleWording.policy_bundle_id == draft)
            .values(**reviewed)
        )
        issues = run_checks(await load_snapshot(db, world.a.tenant_id, draft), (PolicyLanguage.EN,))
        notes = {
            node.node_key: node.text
            for node in await db.scalars(
                select(PolicyNode).where(
                    PolicyNode.policy_bundle_id == draft,
                    PolicyNode.node_type == PolicyNodeType.INTERPRETATION,
                )
            )
        }

    assert {"CTX-01", "CTRL-01", "FACT-01", "FACT-02", "FACT-03", "IMG-01"} == UNQUOTED
    assert notes == {f"{rid}-I1": rule_of(DOCUMENT, rid)["interpretation"] for rid in UNQUOTED}
    assert CheckCode.MISSING_PROVENANCE not in {issue.code for issue in issues}


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (
            lambda d: rule_of(d, "FED-02")["outcome_policy"].update(mandatory=False),
            "content_sha256",
        ),
        (
            lambda d: (
                rehashed(d)
                if rule_of(d, "FED-02")["source_quotations"][0].update(text="(edited)") is None
                else d
            ),
            "text_sha256",
        ),
        (
            # One character of a quotation changed, the document hash made consistent.
            lambda d: (
                rehashed(d)
                if rule_of(d, "FED-02")["source_quotations"][0].update(
                    text=rule_of(d, "FED-02")["source_quotations"][0]["text"][:-1] + "!"
                )
                is None
                else d
            ),
            "text_sha256",
        ),
        (lambda d: d["bundle"].update(content_sha256="0" * 64), "content_sha256"),
    ],
    ids=["content", "quotation", "one-character", "document-hash"],
)
async def test_an_edited_document_is_refused_and_nothing_is_written(
    connection: AsyncConnection, world: World, draft: UUID, edit: Any, message: str
) -> None:
    document = copy.deepcopy(DOCUMENT)
    edit(document)

    with pytest.raises(PolicyGraphImportError, match=message):
        await run_import(connection, world, draft, document)

    async with owner_session(connection, world.a.tenant_id) as db:
        assert await count(db, PolicyNode, draft) == 0
        assert (
            await db.scalar(select(PolicyBundle.contract_sha256).where(PolicyBundle.id == draft))
            is None
        )


@pytest.mark.parametrize(
    ("field", "edit", "message"),
    [
        ("language", lambda d: d["scope"].update(enabled_languages=["fr"]), "enabled_languages"),
        (
            "check method",
            lambda d: rule_of(d, "FED-02")["check"].update(method="telepathy"),
            "telepathy",
        ),
        ("gate", lambda d: rule_of(d, "FED-02").update(gate="vibes"), "gate"),
        (
            "post wording",
            lambda d: rule_of(d, "FED-04")["required_post_wording"].update(
                source="study_snapshot.x"
            ),
            "source",
        ),
        (
            "caption files only",
            lambda d: rule_of(d, "FED-02")["check"].update(inputs=["video_captions"]),
            "not supported",
        ),
        (
            "unknown input",
            lambda d: rule_of(d, "FED-02")["check"].update(inputs=["text", "tex"]),
            "unknown input",
        ),
        (
            "channel",
            lambda d: rule_of(d, "CHV-01")["applicability"].update(channel=["Facebook"]),
            "CHV-01: channel .* is not one the import knows",
        ),
        (
            "network the import lacks",
            lambda d: (
                d["scope"]["enabled_channels"].append("x"),
                rule_of(d, "CHV-01")["applicability"].update(channel=["x"]),
            ),
            r"CHV-01: channel \['x'\] is not one the import knows",
        ),
        (
            "on_violation",
            lambda d: rule_of(d, "FED-02")["outcome_policy"].update(on_violation="MAYBE"),
            "on_violation",
        ),
        (
            "no provenance",
            lambda d: rule_of(d, "FACT-02").pop("interpretation"),
            "FACT-02: neither a source quotation nor an interpretation",
        ),
        (
            "no Spanish terms",
            lambda d: rule_of(d, "FED-04")["check"]["prohibited_phrases_by_language"].pop("es"),
            "FED-04: lexical rule without a term list for es",
        ),
        (
            "blank Spanish term",
            lambda d: rule_of(d, "FED-03")["check"]["prohibited_phrases_by_language"]["es"].append(
                " "
            ),
            "FED-03: a es term is blank",
        ),
        (
            "long Spanish term",
            lambda d: rule_of(d, "FED-03")["check"]["prohibited_phrases_by_language"]["es"].append(
                "x" * 201
            ),
            "FED-03: a es term is blank or over 200",
        ),
        (
            "legacy id of another rule",
            lambda d: rule_of(d, "FED-03").update(legacy_ids=["FED-02"]),
            "legacy_ids collide with other ids: FED-02",
        ),
        (
            "legacy id twice",
            lambda d: rule_of(d, "FED-03").update(legacy_ids=["REC-07"]),
            "legacy_ids collide with other ids: REC-07",
        ),
    ],
)
async def test_one_wrong_value_per_mapped_field_is_refused(
    connection: AsyncConnection, world: World, draft: UUID, field: str, edit: Any, message: str
) -> None:
    document = copy.deepcopy(DOCUMENT)
    edit(document)

    with pytest.raises(PolicyGraphImportError, match=message):
        await run_import(connection, world, draft, rehashed(document))

    async with owner_session(connection, world.a.tenant_id) as db:
        assert await count(db, PolicyNode, draft) == 0, field


async def test_the_same_document_again_changes_nothing_and_another_is_refused(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))
    other = copy.deepcopy(DOCUMENT)
    other["rules"][1]["title"] += " (renamed)"  # FED-01 is not a graph rule: still another document

    with pytest.raises(PolicyGraphImportError, match="holds another document"):
        await run_import(connection, world, draft, rehashed(other))

    async with owner_session(connection, world.a.tenant_id) as db:
        assert await count(db, PolicyRuleRecord, draft) == len(RUNTIME)


async def test_the_bundle_fields_the_runtime_reads_are_stored_per_rule(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))

    async with owner_session(connection, world.a.tenant_id) as db:
        outcomes = dict(
            (
                await db.execute(
                    select(PolicyRuleRecord.rule_id, PolicyRuleRecord.violation_outcome).where(
                        PolicyRuleRecord.policy_bundle_id == draft
                    )
                )
            ).all()
        )
        nodes = {
            node.node_key: node
            for node in await db.scalars(
                select(PolicyNode).where(PolicyNode.policy_bundle_id == draft)
            )
        }

    # Every rule's on_violation is kept: the importer never makes up a FAIL.
    assert outcomes == {
        rid: ViolationOutcome(rule_of(DOCUMENT, rid)["outcome_policy"]["on_violation"])
        for rid in RUNTIME
    }
    assert {outcomes[r] for r in ("FED-07", "FED-08", "IMG-01")} == {ViolationOutcome.NEEDS_REVIEW}
    assert outcomes["FED-09"] is ViolationOutcome.ADVISORY
    assert outcomes["CTX-01"] is ViolationOutcome.UNABLE_TO_ASSESS
    assert outcomes["FED-02"] is ViolationOutcome.FAIL
    # Channel content rules are conditions on the node; FED-07 needs the compensation statement.
    assert nodes["CHV-01"].channels == ["facebook", "instagram", "threads"]
    assert nodes["CHV-02"].channels == ["youtube"]
    assert nodes["CHV-03"].channels == ["tiktok"]
    assert nodes["FED-07"].required_study_fact == "compensation_statement"
    assert nodes["FED-02"].channels == []
    assert nodes["FED-02"].required_study_fact is None


async def test_an_interpretation_is_never_imported_approved(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    document = copy.deepcopy(DOCUMENT)
    rule_of(document, "FACT-02")["approval"] = {
        **rule_of(document, "FACT-02")["approval"],
        "status": "APPROVED",
    }

    await run_import(connection, world, draft, rehashed(document))

    async with owner_session(connection, world.a.tenant_id) as db:
        rule = await db.scalar(
            select(PolicyNode).where(
                PolicyNode.policy_bundle_id == draft, PolicyNode.node_key == "FACT-02"
            )
        )
        note = await db.scalar(
            select(PolicyNode).where(
                PolicyNode.policy_bundle_id == draft, PolicyNode.node_key == "FACT-02-I1"
            )
        )
        edge_states = await db.scalars(
            select(PolicyEdge.review_state)
            .join(PolicyNode, PolicyNode.id == PolicyEdge.to_node_id)
            .where(PolicyEdge.policy_bundle_id == draft, PolicyNode.node_key == "FACT-02-I1")
        )
    assert rule is not None
    assert rule.review_state is ReviewState.APPROVED
    assert note is not None
    assert note.review_state is ReviewState.PROPOSED
    assert list(edge_states) == [ReviewState.PROPOSED]


async def test_wordings_are_written_per_enabled_language(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))

    async with owner_session(connection, world.a.tenant_id) as db:
        rows = (
            await db.execute(
                select(
                    PolicyRuleRecord.rule_id,
                    PolicyRuleWording.language,
                    PolicyRuleWording.kind,
                    PolicyRuleWording.text,
                )
                .join(PolicyRuleRecord, PolicyRuleRecord.id == PolicyRuleWording.policy_rule_id)
                .where(PolicyRuleWording.policy_bundle_id == draft)
            )
        ).all()
        columns = dict(
            (
                await db.execute(
                    select(PolicyRuleRecord.rule_id, PolicyRuleRecord.prohibited_phrases).where(
                        PolicyRuleRecord.policy_bundle_id == draft
                    )
                )
            ).all()
        )

    phrases = {
        (r.rule_id, r.language): {r.text} for r in rows if r.kind is WordingKind.PROHIBITED_PHRASE
    }
    for rid in ("FED-03", "FED-04", "FED-06"):
        by_language = rule_of(DOCUMENT, rid)["check"]["prohibited_phrases_by_language"]
        for language in ("en", "es"):
            stored = {
                r.text
                for r in rows
                if r.rule_id == rid
                and r.language.value == language
                and r.kind is WordingKind.PROHIBITED_PHRASE
            }
            assert stored == set(by_language[language]), (rid, language)
        # The rule row (read by validation today) keeps the English list only.
        assert columns[rid] == by_language["en"]
    # Rules whose lists are hints for the judge (semantic) get no hard phrase.
    assert not {rid for rid, _ in phrases} - {"FED-03", "FED-04", "FED-06"}
    pointers = {
        (r.rule_id, r.language.value) for r in rows if r.kind is WordingKind.STUDY_APPROVED_WORDING
    }
    assert pointers == {("FACT-02", "en"), ("FACT-02", "es"), ("FED-04", "en"), ("FED-04", "es")}


async def test_a_changed_field_of_every_kind_is_another_document(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT))
    edits: list[Callable[[dict[str, Any]], object]] = [
        lambda d: rule_of(d, "CHV-01")["applicability"].update(
            channel=["facebook"]
        ),  # node condition
        lambda d: rule_of(d, "FED-02")["outcome_policy"].update(
            on_violation="NEEDS_REVIEW"
        ),  # rule field
        lambda d: rule_of(d, "FACT-02").update(interpretation="Another meaning."),  # node and edge
        lambda d: rule_of(d, "FED-06")["check"]["prohibited_phrases_by_language"]["es"].append(
            "gratis!"
        ),  # wording
        lambda d: rule_of(d, "FED-02").update(approval={"status": "REJECTED"}),  # review state
    ]
    for edit in edits:
        other = copy.deepcopy(DOCUMENT)
        edit(other)
        with pytest.raises(PolicyGraphImportError, match="holds another document"):
            await run_import(connection, world, draft, rehashed(other))


async def test_another_tenants_bundle_is_not_found(
    connection: AsyncConnection, world: World
) -> None:
    async with as_tenant_owner(connection, world.b.tenant_id):
        other = await add_policy_bundle(
            connection, world.b.tenant_id, 50, BundleLifecycleState.DRAFT
        )

    with pytest.raises(PolicyGraphImportError, match="not found for this tenant"):
        await run_import(connection, world, other, copy.deepcopy(DOCUMENT))


async def test_the_old_candidate_file_is_refused_with_its_reason(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    # v0.3 has no interpretation text and no per-language term lists; it is not importable as v1.0.
    with pytest.raises(
        PolicyGraphImportError, match="CTX-01: neither a source quotation nor an interpretation"
    ):
        await run_import(connection, world, draft, load_document(V03_PATH))

    async with owner_session(connection, world.a.tenant_id) as db:
        assert await count(db, PolicyNode, draft) == 0


async def test_only_a_draft_takes_an_import(connection: AsyncConnection, world: World) -> None:
    assert world.a.policy_bundle_id is not None

    with pytest.raises(PolicyGraphImportError, match="import into a DRAFT"):
        await run_import(connection, world, world.a.policy_bundle_id, copy.deepcopy(DOCUMENT))


async def test_a_bundle_document_needs_its_checksum(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    async with as_tenant_owner(connection, world.a.tenant_id):
        with pytest.raises(IntegrityError, match="contract_has_checksum"):
            async with connection.begin_nested():
                await connection.execute(
                    update(PolicyBundle)
                    .where(PolicyBundle.id == draft)
                    .values(contract_document={"rules": []})
                )


# ---- Reading the file


def test_a_repeated_key_in_the_file_is_refused(tmp_path: Path) -> None:
    # A second "approval" would otherwise win, and the checksum of the parsed document matches.
    path = tmp_path / "bundle.json"
    path.write_text('{"bundle": {"approval": "a", "approval": "b"}}', encoding="utf-8")

    with pytest.raises(PolicyGraphImportError, match="Repeated keys in one object: approval"):
        load_document(path)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_number_constant_is_refused(tmp_path: Path, constant: str) -> None:
    path = tmp_path / "bundle.json"
    path.write_text(f'{{"bundle": {{"weight": {constant}}}}}', encoding="utf-8")

    with pytest.raises(PolicyGraphImportError, match=f"{constant} is not a JSON number"):
        load_document(path)


def test_a_file_over_the_size_cap_is_refused_before_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    path.write_text('{"bundle": "0123456789"}', encoding="utf-8")
    size = path.stat().st_size

    assert load_document(path, max_bytes=size) == {"bundle": "0123456789"}
    with pytest.raises(PolicyGraphImportError, match=f"at most {size - 1} bytes"):
        load_document(path, max_bytes=size - 1)


def test_a_file_that_is_not_utf8_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    path.write_bytes(b'{"bundle": "caf\xe9"}')

    with pytest.raises(PolicyGraphImportError, match="UTF-8 JSON"):
        load_document(path)


async def test_irb_01_is_stored_as_an_advisory_irb_flag_rule_with_both_term_lists(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT_V1_1))

    by_language = rule_of(DOCUMENT_V1_1, "IRB-01")["check"]["prohibited_phrases_by_language"]
    async with owner_session(connection, world.a.tenant_id) as db:
        rule = await db.scalar(
            select(PolicyRuleRecord).where(
                PolicyRuleRecord.policy_bundle_id == draft, PolicyRuleRecord.rule_id == "IRB-01"
            )
        )
        node = await db.scalar(
            select(PolicyNode).where(
                PolicyNode.policy_bundle_id == draft, PolicyNode.node_key == "IRB-01"
            )
        )
        stored = {
            (language, text)
            for language, text in (
                await db.execute(
                    select(PolicyRuleWording.language, PolicyRuleWording.text).where(
                        PolicyRuleWording.policy_rule_id == (rule.id if rule else None),
                        PolicyRuleWording.kind == WordingKind.PROHIBITED_PHRASE,
                    )
                )
            ).all()
        }
    assert rule is not None
    assert node is not None
    assert rule.check_type is CheckType.IRB_FLAG
    assert rule.mandatory is False
    assert rule.violation_outcome is ViolationOutcome.ADVISORY
    assert rule.prohibited_phrases == by_language["en"]
    assert {(language.value, text) for language, text in stored} == {
        (language, text) for language, texts in by_language.items() for text in texts
    }
    assert node.review_state is ReviewState.PROPOSED
    assert node.approved is False
    assert node.study_ids == []
    # Every other rule of the bundle is stored as before: only IRB-01 is an irb_flag rule.
    async with owner_session(connection, world.a.tenant_id) as db:
        flagged = set(
            await db.scalars(
                select(PolicyRuleRecord.rule_id).where(
                    PolicyRuleRecord.policy_bundle_id == draft,
                    PolicyRuleRecord.check_type == CheckType.IRB_FLAG,
                )
            )
        )
    assert flagged == {"IRB-01"}


async def test_v1_2_stores_video_on_the_decided_rule_nodes_and_exports_unchanged(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    # D-20: the rules a video is checked against; the active policy's applies_to is these kinds.
    video_rules = {
        *(f"FED-0{n}" for n in range(2, 10)),
        *("FACT-01", "FACT-02", "CTRL-01", "IMG-01", "CHV-01", "CHV-02", "CHV-03", "IRB-01"),
    }
    await run_import(connection, world, draft, copy.deepcopy(DOCUMENT_V1_2))

    async with owner_session(connection, world.a.tenant_id) as db:
        kinds = {
            key: [str(kind) for kind in input_kinds]
            for key, input_kinds in (
                await db.execute(
                    select(PolicyNode.node_key, PolicyNode.input_kinds).where(
                        PolicyNode.policy_bundle_id == draft,
                        PolicyNode.node_type == PolicyNodeType.RULE,
                    )
                )
            ).all()
        }
        versions = dict(
            (
                await db.execute(
                    select(PolicyRuleRecord.rule_id, PolicyRuleRecord.rule_version).where(
                        PolicyRuleRecord.policy_bundle_id == draft
                    )
                )
            ).all()
        )
    assert {key for key, value in kinds.items() if "video" in value} == video_rules
    assert kinds["FED-02"] == ["brief", "text", "image_text", "video"]
    assert kinds["IMG-01"] == ["image", "video"]
    assert kinds["FACT-02"] == ["text", "video"]
    assert versions == {
        rid: rule_of(DOCUMENT_V1_2, rid)["rule_version"] for rid in runtime_rule_ids(DOCUMENT_V1_2)
    }
    assert canonical(await export_policy_bundle_of(connection, world, draft)) == canonical(
        DOCUMENT_V1_2
    )


async def test_v1_2_1_stores_each_check_name_and_drops_video_from_fact_02(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    document = load_document(BUNDLE_V1_2_PATH.with_name("nrc-ipb-bundle-v1.2.1.json"))
    await run_import(connection, world, draft, copy.deepcopy(document))

    async with owner_session(connection, world.a.tenant_id) as db:
        names = dict(
            (
                await db.execute(
                    select(PolicyRuleRecord.rule_id, PolicyRuleRecord.check_name).where(
                        PolicyRuleRecord.policy_bundle_id == draft
                    )
                )
            ).all()
        )
        kinds = {
            key: [str(kind) for kind in input_kinds]
            for key, input_kinds in (
                await db.execute(
                    select(PolicyNode.node_key, PolicyNode.input_kinds).where(
                        PolicyNode.policy_bundle_id == draft,
                        PolicyNode.node_type == PolicyNodeType.RULE,
                    )
                )
            ).all()
        }
    assert {rule_id: name for rule_id, name in names.items() if name is not None} == {
        "FACT-01": CheckName.STUDY_FACTS,
        "FACT-02": CheckName.REQUIRED_WORDING,
        "FACT-03": CheckName.SUGGESTION_ONLY,
        "CTRL-01": CheckName.CONTACT_MATCH,
        "CTX-01": CheckName.SNAPSHOT_COMPLETE,
        "FED-11": CheckName.POST_LANGUAGE,
    }
    assert kinds["FACT-02"] == ["text"]
    assert "video" in kinds["FACT-01"]
    assert canonical(await export_policy_bundle_of(connection, world, draft)) == canonical(document)


def runtime_rule_ids(document: dict[str, Any]) -> set[str]:
    return {rule.rule_id for rule in runtime_rules(verify_document(document))}


async def test_an_irb_flag_rule_scoped_with_study_ids_is_stored_and_read_back_with_them(
    connection: AsyncConnection, world: World, draft: UUID
) -> None:
    study_ids = [uuid4(), uuid4()]
    document = copy.deepcopy(DOCUMENT_V1_1)
    rule_of(document, "IRB-01")["applicability"]["study_ids"] = [str(s) for s in study_ids]
    await run_import(connection, world, draft, rehashed(document))

    async with owner_session(connection, world.a.tenant_id) as db:
        stored = {
            key: ids
            for key, ids in (
                await db.execute(
                    select(PolicyNode.node_key, PolicyNode.study_ids).where(
                        PolicyNode.policy_bundle_id == draft,
                        PolicyNode.node_type == PolicyNodeType.RULE,
                    )
                )
            ).all()
        }
    assert stored["IRB-01"] == study_ids
    # Rules without the scope stay unrestricted.
    assert stored["FED-02"] == []
    exported = await export_policy_bundle_of(connection, world, draft)
    assert rule_of(exported, "IRB-01")["applicability"]["study_ids"] == [str(s) for s in study_ids]


async def export_policy_bundle_of(
    connection: AsyncConnection, world: World, bundle_id: UUID
) -> dict[str, Any]:
    async with owner_session(connection, world.a.tenant_id) as db:
        return await export_policy_bundle(db, world.a.tenant_id, bundle_id)
