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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.db.session import bind_tenant
from app.models import Creative, ValidationRun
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
from app.services.providers.base import ProviderError, ProviderUnavailableError
from app.services.providers.text_judge import (
    JudgeReply,
    JudgeRequest,
    SimulatedJudgeScenario,
    SimulatedTextJudge,
    TextJudge,
)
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
    bind_test_tenant,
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


async def _work(sessions: Sessions, judge: TextJudge | None = None, **settings: Any) -> int:
    # One worker pass; the SIMULATED judge answers PASS for every rule unless another is given.
    handler = ValidationJobHandler(
        judge=judge or SimulatedTextJudge(SimulatedJudgeScenario.PASS_ALL)
    )
    handlers = dict.fromkeys(JOB_KIND_BY_INPUT.values(), handler)
    return await run_once(
        sessions,
        {},
        None,
        get_settings().model_copy(update=settings),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler(handlers)},
    )


class _IrbJudge:
    """PASS for every rule and a chosen answer to the IRB question; counts both kinds of call."""

    model_id = "test-irb-judge"
    is_simulated = True

    def __init__(
        self, names: tuple[str, ...] = (), *, error: ProviderError | None = None, fake: bool = False
    ) -> None:
        self.names = names
        self.error = error
        self.fake = fake
        self.rule_calls = 0
        self.irb_calls = 0
        self._rules = SimulatedTextJudge(SimulatedJudgeScenario.PASS_ALL)

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        if request.purpose != "irb":
            self.rule_calls += 1
            return await self._rules.judge(request)
        self.irb_calls += 1
        if self.error is not None:
            raise self.error
        mentions = [self._mention(request.text, name) for name in self.names]
        if self.fake:
            mentions = [{**mention, "excerpt": "Not in the text"} for mention in mentions]
        return JudgeReply(
            raw=json.dumps({"mentions": mentions}),
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=True,
        )

    @staticmethod
    def _mention(text: str, name: str) -> dict[str, Any]:
        start = text.index(name)
        return {
            "start": start,
            "end": start + len(name),
            "excerpt": name,
            "kind": "MEDICATION",
            "reason": "It reads like a drug brand name.",
        }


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
    assert done["irb_flag"] == {
        "needed": False,
        "reasons": [],
        "terms": [],
        "suspected": [],
        "model_check": "NOT_RUN",
        "model_id": None,
        "prompt_version": None,
    }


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
    assert done["irb_flag"] == {
        "needed": True,
        "reasons": ["STUDY_SETTING"],
        "terms": [],
        "suspected": [],
        "model_check": "NOT_RUN",
        "model_id": None,
        "prompt_version": None,
    }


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
    assert view["irb_suspected"] is False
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


# ---- the model's "Check IRB" suggestions (NRC-67)

UNLISTED = "Dupixent"
BRIEF = f"Ask about {UNLISTED} in our research study."


async def _suggested_run(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    judge: _IrbJudge,
    prompt: str,
    **settings: Any,
) -> Any:
    _, run_id = await _queued(client, auth, world, prompt=prompt)
    assert await _work(sessions, judge, **settings) == 1
    return await _read(client, auth, world, run_id)


async def test_the_model_suggests_a_name_on_no_list_and_the_run_still_passes(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    judge = _IrbJudge((UNLISTED,))

    done = await _suggested_run(client, auth, world, sessions, judge, BRIEF, irb_model_check=True)

    _assert_outcome_untouched(done)
    flag = done["irb_flag"]
    # Not a need: only the lists, the sponsor and the setting can make one.
    assert (flag["needed"], flag["reasons"], flag["terms"]) == (False, [], [])
    assert flag["model_check"] == "DONE"
    [suggestion] = flag["suspected"]
    assert (suggestion["text"], suggestion["kind"]) == (UNLISTED, "MEDICATION")
    assert BRIEF[suggestion["span"]["start"] : suggestion["span"]["end"]] == UNLISTED
    assert judge.irb_calls == 1


async def test_the_model_is_not_asked_unless_the_check_is_switched_on(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    judge = _IrbJudge((UNLISTED,))

    done = await _suggested_run(client, auth, world, sessions, judge, BRIEF)

    assert judge.irb_calls == 0
    assert (done["irb_flag"]["suspected"], done["irb_flag"]["model_check"]) == ([], "NOT_RUN")


async def test_a_name_the_lists_found_is_not_suggested_again(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    judge = _IrbJudge((PRODUCT,))

    done = await _suggested_run(
        client, auth, world, sessions, judge, f"Learn about {PRODUCT} today.", irb_model_check=True
    )

    flag = done["irb_flag"]
    assert (flag["needed"], flag["suspected"], flag["model_check"]) == (True, [], "DONE")
    assert [term["text"] for term in flag["terms"]] == [PRODUCT]


@pytest.mark.parametrize(
    ("judge", "calls"),
    [
        # An error is not retried; an answer that fails verification is asked again, as the rule
        # judge's is (VALIDATION_MODEL_MAX_ATTEMPTS, 2 by default), then given up.
        (_IrbJudge(error=ProviderUnavailableError("model down")), 1),
        (_IrbJudge((UNLISTED,), fake=True), 2),
    ],
    ids=["provider-error", "quote-not-in-text"],
)
async def test_a_model_that_cannot_answer_never_fails_or_retries_the_validation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    judge: _IrbJudge,
    calls: int,
) -> None:
    done = await _suggested_run(client, auth, world, sessions, judge, BRIEF, irb_model_check=True)

    # The job ended once and stored its run: the advisory call neither failed nor re-ran it.
    _assert_outcome_untouched(done)
    assert (done["irb_flag"]["suspected"], done["irb_flag"]["model_check"]) == ([], "UNAVAILABLE")
    assert judge.irb_calls == calls


@pytest.mark.parametrize("snapshot_facts", [{"irb_review_every_post": True}], indirect=True)
async def test_the_every_post_setting_and_a_suggestion_are_reported_apart(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    done = await _suggested_run(
        client, auth, world, sessions, _IrbJudge((UNLISTED,)), BRIEF, irb_model_check=True
    )

    flag = done["irb_flag"]
    assert (flag["needed"], flag["reasons"]) == (True, ["STUDY_SETTING"])
    assert [item["text"] for item in flag["suspected"]] == [UNLISTED]


@pytest.fixture
def irb_check_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # The API and the worker must agree: the switch is part of the reuse key. The model_on
    # fixture clears the settings cache again at teardown.
    monkeypatch.setenv("IRB_MODEL_CHECK", "true")
    get_settings.cache_clear()


@pytest.mark.usefixtures("irb_check_on")
async def test_a_reused_run_keeps_the_suggestions_and_the_model_that_made_them(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    judge = _IrbJudge((UNLISTED,))
    creative, first_id = await _queued(client, auth, world, prompt=BRIEF)
    await _work(sessions, judge)
    first = await _read(client, auth, world, first_id)

    again = await _validate(client, auth, world.a.tenant_id, creative)
    second = await _read(client, auth, world, again.json()["validation_run_id"])

    assert first["irb_flag"]["model_check"] == "DONE"
    assert second["irb_flag"] == first["irb_flag"]
    assert (first["irb_flag"]["model_id"], first["irb_flag"]["prompt_version"]) == (
        "test-irb-judge",
        "irb-judge-prompt-v1",
    )
    # Reuse paid nothing: the model was asked once, for the first run.
    assert judge.irb_calls == 1


@pytest.mark.usefixtures("irb_check_on")
async def test_a_run_whose_model_check_was_unavailable_is_asked_again_not_reused(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    down = _IrbJudge(error=ProviderUnavailableError("model down"))
    creative, first_id = await _queued(client, auth, world, prompt=BRIEF)
    await _work(sessions, down)
    first = await _read(client, auth, world, first_id)
    assert first["irb_flag"]["model_check"] == "UNAVAILABLE"

    again = await _validate(client, auth, world.a.tenant_id, creative)
    second_id = again.json()["validation_run_id"]
    healthy = _IrbJudge((UNLISTED,))
    assert await _work(sessions, healthy) == 1
    second = await _read(client, auth, world, second_id)

    assert second_id != first_id
    assert second["irb_flag"]["model_check"] == "DONE"
    assert [item["text"] for item in second["irb_flag"]["suspected"]] == [UNLISTED]
    assert healthy.irb_calls == 1


# ---- validation-only (client) captions (NRC-40)

CLIENT = "/v1/marketing/client-creatives"


async def _client_caption_flag(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    caption: str,
) -> dict[str, Any]:
    # A client creative's caption goes to the caption validation job; the flag on its stored run.
    created = await client.post(
        CLIENT,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
            "caption": caption,
        },
    )
    assert created.status_code == 201, created.text
    creative = UUID(created.json()["id"])
    report = await client.post(
        f"{CLIENT}/{creative}/validation-reports",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"version": 1},
    )
    assert report.status_code == 201, report.text
    assert await _work(sessions) == 1
    await bind_test_tenant(connection, world.a.tenant_id)
    [run] = (
        await connection.execute(
            select(ValidationRun.input_kind, ValidationRun.result).where(
                ValidationRun.client_creative_id == creative
            )
        )
    ).all()
    assert run.input_kind is ValidationInputKind.TEXT
    flag: dict[str, Any] = run.result["irb_flag"]
    return flag


async def test_a_client_caption_run_carries_the_irb_flag(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    caption = f"Learn about {PRODUCT} in our research study."

    flag = await _client_caption_flag(client, auth, world, sessions, connection, caption)

    assert flag["needed"] is True
    assert flag["reasons"] == ["TERM_FOUND"]
    [term] = flag["terms"]
    assert (term["text"], term["source"], term["rule_id"]) == (PRODUCT, "BUNDLE_RULE", IRB_RULE_ID)


@pytest.mark.parametrize("snapshot_facts", [{"irb_review_every_post": True}], indirect=True)
async def test_a_clean_client_caption_is_flagged_by_the_studys_every_post_setting(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    flag = await _client_caption_flag(client, auth, world, sessions, connection, CLEAN)

    assert (flag["needed"], flag["reasons"], flag["terms"]) == (True, ["STUDY_SETTING"], [])


@pytest.mark.parametrize("graph", [_irb_graph(study_ids=[OTHER_STUDY])])
async def test_a_rule_scoped_to_another_study_does_not_flag_a_client_caption(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    # The run's Target carries the client creative's own study, so the rule for another one
    # stays out.
    caption = f"Try {PRODUCT} today."

    flag = await _client_caption_flag(client, auth, world, sessions, connection, caption)

    assert flag["needed"] is False
