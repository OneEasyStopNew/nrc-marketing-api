# The IRB flag on stored validation runs (NRC-67): study facts and the bundle's irb_flag rules
# raise a notice beside the outcome; it never changes the outcome, a rule result or a gap.

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.db.session import bind_tenant
from app.models import Creative
from app.models.enums import (
    Channel,
    CheckType,
    Gate,
    MissingContextCode,
    Outcome,
    PolicyLanguage,
    PolicyNodeType,
    PostFormat,
    Severity,
    ValidationInputKind,
)
from app.schemas.policies import PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import IrbFlag, SourceReference
from app.services import irb_flag, irb_rules, policies, rules, validations
from app.services.policy_context.manifest import (
    ContextManifest,
    ContextScope,
    ManifestRule,
    MissingContext,
)
from app.services.providers.text_judge import SimulatedJudgeScenario, SimulatedTextJudge
from app.services.validations import JOB_KIND_BY_INPUT, VALIDATION_RUN_EVENT
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from scripts.import_policy_graph import NodeImport, PolicyGraphImport, RuleImport
from scripts.seed_demo import SYNTHETIC_FACTS, demo_policy_rules
from tests import conftest
from tests.approval_flow import create_creative, get_manifest, validate
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    Sessions,
    World,
    as_role,
    deterministic_synthetic_graph,
)

API = "/v1/marketing"

# Labelled synthetic names: not real products, laboratories or sponsors.
PRODUCT = "Zorvelex"
SPONSOR = "Globex Therapeutics"
CLEAN = "Invite adults with high blood pressure to learn about our research study."
# A study the seeded tenant does not have.
OTHER_STUDY = UUID("00000000-0000-4000-8000-0000000000a1")
IRB_RULE_ID = "IRB-01"
# The version tests/conftest.py gives the seeded bundle.
SEEDED_BUNDLE_VERSION = 1


def _irb_graph(
    *,
    study_ids: list[UUID] | None = None,
    input_kinds: list[ValidationInputKind] | None = None,
    effective_to: datetime | None = None,
) -> PolicyGraphImport:
    base = deterministic_synthetic_graph()
    node = NodeImport(
        node_key=IRB_RULE_ID,
        node_type=PolicyNodeType.RULE,
        text="[SYNTHETIC] A post naming a medication needs IRB review.",
        approved=True,
        clause_ref="FDA-4",
        study_ids=study_ids or [],
        input_kinds=input_kinds or [],
        effective_to=effective_to,
    )
    rule = RuleImport(
        node_key=IRB_RULE_ID,
        rule_id=IRB_RULE_ID,
        rule_version=1,
        title="Needs IRB",
        requirement="A post naming a medication needs IRB review.",
        gate=Gate.POLICY,
        severity=Severity.MINOR,
        mandatory=False,
        check_type=CheckType.IRB_FLAG,
        prohibited_phrases=[PRODUCT],
    )
    return base.model_copy(update={"nodes": [*base.nodes, node], "rules": [*base.rules, rule]})


@pytest.fixture(autouse=True)
def snapshot_facts(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    # The seeded study's facts, changed before the world is seeded (autouse runs first).
    for key, value in getattr(request, "param", {}).items():
        monkeypatch.setitem(SYNTHETIC_FACTS, key, value)


@pytest.fixture(autouse=True)
def bundle_lists_the_irb_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    # The graph import requires the bundle's own rule list to name the same rules as the graph.
    rule = PolicyRule(
        rule_id=IRB_RULE_ID,
        rule_version=1,
        title="Needs IRB",
        requirement="A post naming a medication needs IRB review.",
        gate=Gate.POLICY,
        severity=Severity.MINOR,
        mandatory=False,
        applies_to=[ValidationInputKind.BRIEF, ValidationInputKind.TEXT],
        source=SourceReference(source_id="synthetic:irb", clause=IRB_RULE_ID),
    ).model_dump(mode="json")
    monkeypatch.setattr(conftest, "demo_policy_rules", lambda: [*demo_policy_rules(), rule])


@pytest.fixture
def graph() -> PolicyGraphImport:
    return _irb_graph()


@pytest.fixture(autouse=True)
def model_on() -> Iterator[None]:
    # The env is restored before the cache is cleared, so later tests never see these settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _work(sessions: Sessions) -> int:
    # One worker pass with the SIMULATED judge answering PASS for every rule.
    handler = ValidationJobHandler(judge=SimulatedTextJudge(SimulatedJudgeScenario.PASS_ALL))
    handlers = dict.fromkeys(JOB_KIND_BY_INPUT.values(), handler)
    return await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler(handlers)},
    )


async def _validate(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant_id: UUID, creative: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"{API}/validations",
        headers=auth("creator-a", tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": creative["version"],
            "input_kind": "brief",
        },
    )


async def _queued(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, prompt: str
) -> tuple[dict[str, Any], str]:
    creative = await create_creative(client, auth, world.a, prompt=prompt, caption=None)
    response = await _validate(client, auth, world.a.tenant_id, creative)
    assert response.status_code == 202, response.text
    return creative, response.json()["validation_run_id"]


async def _read(client: httpx.AsyncClient, auth: AuthHeaders, world: World, run_id: str) -> Any:
    response = await client.get(
        f"{API}/validations/{run_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _flagged_run(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions, prompt: str
) -> Any:
    _, run_id = await _queued(client, auth, world, prompt=prompt)
    assert await _work(sessions) == 1
    return await _read(client, auth, world, run_id)


def _assert_outcome_untouched(done: dict[str, Any]) -> None:
    # The flag is a notice: the run passes, every rule result is the code's, and no rule or gap
    # names the IRB rule.
    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "PASS")
    assert IRB_RULE_ID not in {r["rule_id"] for r in done["rule_results"]}
    assert IRB_RULE_ID not in {g["rule_id"] for g in done["coverage_gaps"]}
    assert {r["result"] for r in done["rule_results"]} == {"PASS"}


async def test_a_clean_caption_is_checked_and_has_no_flag(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _flagged_run(client, auth, world, sessions, CLEAN)

    _assert_outcome_untouched(done)
    assert done["irb_flag"] == {"needed": False, "reasons": [], "terms": []}


async def test_a_bundle_irb_rule_flags_the_word_and_leaves_the_outcome(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    prompt = f"Learn about {PRODUCT} in our research study."
    done = await _flagged_run(client, auth, world, sessions, prompt)

    _assert_outcome_untouched(done)
    flag = done["irb_flag"]
    assert flag["needed"] is True
    assert flag["reasons"] == ["TERM_FOUND"]
    [term] = flag["terms"]
    assert (term["text"], term["source"]) == (PRODUCT, "BUNDLE_RULE")
    assert (term["rule_id"], term["rule_version"]) == (IRB_RULE_ID, 1)
    assert prompt[term["span"]["start"] : term["span"]["end"]] == PRODUCT


@pytest.mark.parametrize("snapshot_facts", [{"sponsor": SPONSOR}], indirect=True)
async def test_the_studys_sponsor_flags_a_post_that_names_it(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _flagged_run(
        client, auth, world, sessions, f"{SPONSOR} invites adults to a research study."
    )

    _assert_outcome_untouched(done)
    assert [(t["text"], t["source"]) for t in done["irb_flag"]["terms"]] == [
        (SPONSOR, "STUDY_SPONSOR")
    ]


@pytest.mark.parametrize("snapshot_facts", [{"irb_review_every_post": True}], indirect=True)
async def test_a_study_marked_for_every_post_flags_a_post_with_no_name(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _flagged_run(client, auth, world, sessions, CLEAN)

    _assert_outcome_untouched(done)
    assert done["irb_flag"] == {"needed": True, "reasons": ["STUDY_SETTING"], "terms": []}


@pytest.mark.parametrize("graph", [_irb_graph(study_ids=[OTHER_STUDY])])
async def test_a_rule_scoped_to_another_study_does_not_flag_this_one(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _flagged_run(client, auth, world, sessions, f"Try {PRODUCT} today.")

    _assert_outcome_untouched(done)
    assert done["irb_flag"]["needed"] is False


@pytest.mark.parametrize("graph", [_irb_graph(study_ids=[OTHER_STUDY])])
async def test_a_study_scoped_rule_applies_only_to_the_study_it_names(
    world: World, sessions: Sessions
) -> None:
    # The rule loader itself: the same bundle gives the rule to the named study and not to the
    # seeded one.
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        policy = await policies.get_policy_version(db, world.a.tenant_id, SEEDED_BUNDLE_VERSION)
        facts = StudyFacts.model_validate(SYNTHETIC_FACTS)
        scope = ContextScope(
            input_kind=ValidationInputKind.BRIEF,
            channel=Channel.FACEBOOK,
            post_format=PostFormat.FEED_IMAGE,
            language=PolicyLanguage.EN,
            evaluated_at=datetime.now(UTC),
        )
        named = await irb_rules.applicable_irb_rules(
            db, world.a.tenant_id, policy, scope, OTHER_STUDY, facts
        )
        seeded = await irb_rules.applicable_irb_rules(
            db, world.a.tenant_id, policy, scope, world.a.study_id, facts
        )

    assert [(rule.rule_id, rule.phrases) for rule in named] == [(IRB_RULE_ID, (PRODUCT,))]
    assert seeded == []


async def test_the_review_read_carries_the_flag_beside_the_manifest(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> None:
    creative = await create_creative(
        client, auth, world.a, prompt=f"Try {PRODUCT} today.", caption="Join our research study."
    )
    for kind in ("brief", "text"):
        await validate(client, auth, world.a.tenant_id, creative["id"], 1, kind, sessions)
    await as_role(connection, APP_ROLE)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"], account=None)

    assert view["irb_needed"] is True
    by_kind = {item["input_kind"]: item["irb_flag"] for item in view["irb_flags"]}
    assert by_kind["brief"]["needed"] is True
    assert by_kind["text"]["needed"] is False
    # A notice, not a gate: no blocker or adjudication names it, and the hashed manifest does
    # not carry it, so an approval made before this change is not made stale by it.
    assert not any("IRB" in blocker["code"] for blocker in view["blockers"])
    assert view["adjudications_required"] == []
    assert "irb" not in json.dumps(view["manifest"]).lower()


def test_a_run_stored_before_the_flag_existed_reads_as_not_checked() -> None:
    old: dict[str, object] = {
        "gates": [],
        "rule_results": [],
        "findings": [],
        "coverage_gaps": [],
    }

    assert validations.StoredResult.model_validate(old).irb_flag is None


def test_the_text_set_rolls_the_field_flags_up() -> None:
    needed = IrbFlag(needed=True, reasons=[], terms=[])
    clear = IrbFlag(needed=False, reasons=[], terms=[])

    assert irb_flag.any_needed([]) is None
    assert irb_flag.any_needed([None, None]) is None
    assert irb_flag.any_needed([clear, clear]) is False
    # One unchecked run may still carry the flag, so "no" needs every run checked.
    assert irb_flag.any_needed([clear, None]) is None
    assert irb_flag.any_needed([needed, None]) is True
    assert irb_flag.any_needed([clear, needed]) is True


@pytest.mark.parametrize("graph", [_irb_graph(input_kinds=[ValidationInputKind.IMAGE_TEXT])])
async def test_text_read_from_an_image_gets_the_bundle_rules_for_image_text(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    # An image run's OCR text is checked as text shown in an image: a rule that names image_text
    # applies, so a medication printed in the picture is flagged.
    creative = await create_creative(client, auth, world.a)
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        policy = await policies.get_policy_version(db, world.a.tenant_id, SEEDED_BUNDLE_VERSION)
        target = await validations.load_target(
            db, (Creative.tenant_id == world.a.tenant_id,), UUID(creative["id"]), 1
        )
        flagged = await validations.irb_flag_of(
            db,
            world.a.tenant_id,
            policy,
            ValidationInputKind.IMAGE,
            f"{PRODUCT} works fast",
            target,
            datetime.now(UTC),
        )
        brief = await validations.irb_flag_of(
            db,
            world.a.tenant_id,
            policy,
            ValidationInputKind.BRIEF,
            f"{PRODUCT} works fast",
            target,
            datetime.now(UTC),
        )

    assert flagged.needed
    assert [term.text for term in flagged.terms] == [PRODUCT]
    # The same rule does not name the brief kind, so a brief is not flagged by it.
    assert not brief.needed


def test_an_irb_flag_rule_is_never_mandatory_and_its_context_gaps_name_no_rule() -> None:
    rule = ManifestRule(
        rule_id=IRB_RULE_ID,
        rule_version=1,
        node_key=IRB_RULE_ID,
        mandatory=True,
        check_type=CheckType.IRB_FLAG,
        gate=Gate.POLICY,
        severity=Severity.MINOR,
    )
    # apply_policy_context reads only these three parts of the manifest.
    manifest = cast(
        ContextManifest,
        SimpleNamespace(
            required_rules=(rule,),
            optional_rules=(),
            missing_context=(
                MissingContext(code=MissingContextCode.SOURCE_MISSING, rule_id=IRB_RULE_ID),
                MissingContext(code=MissingContextCode.TRAVERSAL_TRUNCATED),
            ),
        ),
    )
    evaluation = rules.Evaluation(
        outcome=Outcome.PASS, gates=[], rule_results=[], findings=[], coverage_gaps=[]
    )

    result = rules.apply_policy_context(evaluation, {}, manifest)

    # No gap names the rule (the approval gate reads a gap on a rule with no result as an
    # incomplete validation), and a cut-short walk has no mandatory rule left to affect.
    assert result.coverage_gaps == []
    assert result.outcome is Outcome.PASS


async def test_a_reused_run_carries_the_flag_of_the_run_it_copies(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    prompt = f"Try {PRODUCT} today."
    creative, first_id = await _queued(client, auth, world, prompt=prompt)
    await _work(sessions)
    first = await _read(client, auth, world, first_id)

    again = await _validate(client, auth, world.a.tenant_id, creative)
    assert again.status_code == 202, again.text
    second = await _read(client, auth, world, again.json()["validation_run_id"])

    assert first["irb_flag"]["needed"] is True
    assert second["irb_flag"] == first["irb_flag"]


@pytest.mark.parametrize(
    "graph",
    [_irb_graph(effective_to=datetime(2020, 1, 1, tzinfo=UTC))],
)
async def test_a_rule_past_its_effective_date_does_not_flag(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _flagged_run(client, auth, world, sessions, f"Try {PRODUCT} today.")

    assert done["irb_flag"]["needed"] is False
