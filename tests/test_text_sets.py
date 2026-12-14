# One-click text validation (NRC-7): POST /validations/text-sets queues a run per text field and
# a suggestion job; the worker checks the fields, then proposes rewrites with the SIMULATED model.
# Tenant A's graph is checked by code alone (conftest default), so fields need no model call and
# the simulator scenario only drives the suggestion step.

import json
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import Job, TextSuggestion
from app.services import text_suggestions
from app.services.providers.text_judge import (
    JudgeReply,
    JudgeRequest,
    SimulatedJudgeScenario,
    SimulatedTextJudge,
)
from app.services.validations import (
    TEXT_SUGGESTION_JOB_KIND,
    VALIDATION_JOB_KINDS,
    VALIDATION_RUN_EVENT,
)
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from tests.conftest import APP_ROLE, WORKER_ROLE, AuthHeaders, Sessions, World, as_role, owner_sql

API = "/v1/marketing"
CLEAN_PROMPT = "Adults with high blood pressure talk with a nurse in a bright clinic waiting room."
RISKY_PROMPT = f"Guaranteed results. {CLEAN_PROMPT}"
DISCLOSURE = "This is a research study. Taking part is voluntary."
CLEAN_CAPTION = f"Do you have high blood pressure? Learn about our study. {DISCLOSURE}"
NO_DISCLOSURE_CAPTION = "Do you have high blood pressure? Learn about our study."
SCENARIO = SimulatedJudgeScenario


@pytest.fixture(autouse=True)
def model_on() -> Iterator[None]:
    # The env is restored before the cache is cleared, so later tests never see these settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


class CountingJudge(SimulatedTextJudge):
    def __init__(self, scenario: SimulatedJudgeScenario = SCENARIO.PASS_ALL) -> None:
        super().__init__(scenario)
        self.calls = 0

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.calls += 1
        return await super().judge(request)


# A suggestion job that ran before its fields is put back a few seconds out (WAIT_SECONDS plus
# the worker's handling). Only that wait: a model retry has counted an attempt, and tests that
# hold a field back use an hour, far past this window.
_SUGGESTION_WAIT_WINDOW_SECONDS = 30
_SUGGESTION_WAIT_DUE = text(
    "UPDATE outbox_events SET available_at = now() WHERE processed_at IS NULL"
    " AND available_at > now() AND available_at <= now() + make_interval(secs => :wait)"
    " AND job_id IN (SELECT id FROM jobs WHERE kind = :kind AND attempt_count = 0)"
    " RETURNING id"
)


async def _work(
    sessions: Sessions,
    scenario: SimulatedJudgeScenario = SCENARIO.PASS_ALL,
    *,
    judge: SimulatedTextJudge | None = None,
    **settings: Any,
) -> int:
    handler = ValidationJobHandler(judge=judge or SimulatedTextJudge(scenario))
    run_settings = get_settings().model_copy(update=settings)
    handlers = {VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(VALIDATION_JOB_KINDS, handler))}
    ran = await run_once(sessions, {}, None, run_settings, event_handlers=handlers)
    # Leased before its fields, the suggestion job waits and misses this pass (flaky in CI):
    # bring only that short wait forward and run again.
    for _ in range(3):
        async with sessions() as db:
            params = {"kind": TEXT_SUGGESTION_JOB_KIND, "wait": _SUGGESTION_WAIT_WINDOW_SECONDS}
            moved = (await db.execute(_SUGGESTION_WAIT_DUE, params)).all()
            await db.commit()
        if not moved:
            break
        ran += await run_once(sessions, {}, None, run_settings, event_handlers=handlers)
    return ran


async def _creative(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    prompt: str = CLEAN_PROMPT,
    caption: str | None = None,
    image_text: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "study_id": str(world.a.study_id),
        "prompt": prompt,
        "language": "en",
        "channel": "facebook",
        "post_format": "feed_image",
    }
    if caption is not None:
        body["caption"] = caption
    if image_text is not None:
        body["image_text"] = image_text
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


async def _post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    creative: dict[str, Any],
    *,
    key: str | None = None,
    sub: str = "creator-a",
) -> httpx.Response:
    return await client.post(
        f"{API}/validations/text-sets",
        headers=auth(sub, world.a.tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json={"creative_id": creative["id"], "creative_version": creative["version"]},
    )


async def _accepted(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: dict[str, Any]
) -> dict[str, Any]:
    response = await _post(client, auth, world, creative)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def _read(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, set_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"{API}/validations/text-sets/{set_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _sql(sessions: Sessions, statement: str, **params: object) -> None:
    # Test set-up on the worker's connection (it may update jobs and outbox events).
    async with sessions() as db:
        await db.execute(text(statement), params)
        await db.commit()


async def _count_jobs(connection: AsyncConnection, world: World) -> int:
    count = await connection.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.tenant_id == world.a.tenant_id, Job.kind.in_(VALIDATION_JOB_KINDS))
    )
    return int(count or 0)


async def test_a_brief_only_draft_validates_its_brief_and_needs_no_suggestion(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world)

    accepted = await _accepted(client, auth, world, creative)
    assert accepted["state"] == "QUEUED"
    assert [f["input_kind"] for f in accepted["fields"]] == ["brief"]
    assert accepted["not_provided"] == ["image_text", "text"]
    pending = await _read(client, auth, world, accepted["text_set_id"])
    assert (pending["state"], pending["outcome"], pending["suggestions"]["result"]) == (
        "QUEUED",
        None,
        None,
    )

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert (done["state"], done["outcome"], done["is_current"]) == ("SUCCEEDED", "PASS", True)
    assert done["suggestions"]["result"] == "NOT_NEEDED"
    assert done["suggestions"]["items"] == []
    # The brief run is an ordinary run: the generation gate reads it as before.
    eligibility = await client.get(
        f"{API}/creatives/{creative['id']}/generation-eligibility",
        headers=auth("creator-a", world.a.tenant_id),
    )
    assert eligibility.json()["eligible"] is True


async def test_each_field_is_flagged_and_a_failed_field_gets_a_checked_suggestion(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT, NO_DISCLOSURE_CAPTION)
    accepted = await _accepted(client, auth, world, creative)
    assert [f["input_kind"] for f in accepted["fields"]] == ["brief", "text"]

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "FAIL")
    by_kind = {f["input_kind"]: f for f in done["fields"]}
    assert [x["rule_id"] for x in by_kind["brief"]["findings"]] == ["REC-04"]
    assert [x["rule_id"] for x in by_kind["text"]["findings"]] == ["REC-07"]
    gates = {g["gate"]: g["outcome"] for g in done["gates"]}
    assert (gates["policy"], gates["completeness"]) == ("FAIL", "FAIL")
    suggestions = done["suggestions"]
    assert (suggestions["result"], suggestions["is_simulated"]) == ("READY", True)
    assert suggestions["prompt_version"] == text_suggestions.PROMPT_VERSION
    # The caption's simulated fix still lacks the disclosure, so the code checks drop it. The
    # brief gets the simulator's two options, in the order stored.
    item, second = suggestions["items"]
    assert (item["input_kind"], item["rule_ids"], item["scope"]) == (
        "brief",
        ["REC-04"],
        "FLAGGED_PART",
    )
    assert second["input_kind"] == "brief"
    assert second["replacement"] == f"{item['replacement']} [SIMULATED: second option]"
    assert "Guaranteed" not in item["replacement"]
    assert item["rationale"].startswith("SIMULATED: ")


async def test_a_failed_field_job_never_lets_the_set_pass(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, caption=CLEAN_CAPTION)
    accepted = await _accepted(client, auth, world, creative)
    caption_job = accepted["fields"][1]["validation_run_id"]
    await _sql(
        sessions,
        "UPDATE jobs SET state = 'FAILED', completed_at = now() WHERE id = :id",
        id=caption_job,
    )
    await _sql(
        sessions, "UPDATE outbox_events SET processed_at = now() WHERE job_id = :id", id=caption_job
    )

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert [f["state"] for f in done["fields"]] == ["SUCCEEDED", "FAILED"]
    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "NEEDS_REVIEW")


async def test_the_suggestion_job_waits_for_its_fields(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT)
    accepted = await _accepted(client, auth, world, creative)
    brief_job = accepted["fields"][0]["validation_run_id"]
    later = "UPDATE outbox_events SET available_at = now() + interval '1 hour' WHERE job_id = :id"
    await _sql(sessions, later, id=brief_job)

    # Counts of events run aren't asserted: committed events of other tests may be due too.
    await _work(sessions)
    waiting = await _read(client, auth, world, accepted["text_set_id"])
    assert (waiting["state"], waiting["suggestions"]["result"]) == ("RUNNING", None)

    due = (
        "UPDATE outbox_events SET available_at = now() - interval '1 second' "
        "WHERE job_id = ANY(:ids)"
    )
    await _sql(sessions, due, ids=[UUID(brief_job), UUID(accepted["text_set_id"])])
    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert (done["state"], done["outcome"], done["suggestions"]["result"]) == (
        "SUCCEEDED",
        "FAIL",
        "READY",
    )


async def test_past_the_deadline_suggestions_cover_only_finished_fields(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT)
    accepted = await _accepted(client, auth, world, creative)
    later = "UPDATE outbox_events SET available_at = now() + interval '1 hour' WHERE job_id = :id"
    await _sql(sessions, later, id=accepted["fields"][0]["validation_run_id"])
    expired = "UPDATE jobs SET deadline_at = now() - interval '1 minute' WHERE id = :id"
    await _sql(sessions, expired, id=accepted["text_set_id"])

    await _work(sessions)
    read = await _read(client, auth, world, accepted["text_set_id"])

    # Nothing stored failed yet, so nothing to rewrite; the brief is still queued.
    assert read["suggestions"]["result"] == "NOT_NEEDED"
    assert (read["state"], read["outcome"]) == ("RUNNING", None)


async def test_with_the_model_off_suggestions_are_unavailable_and_the_outcome_stands(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT)
    accepted = await _accepted(client, auth, world, creative)

    handler = ValidationJobHandler()
    await run_once(
        sessions,
        {},
        None,
        get_settings().model_copy(update={"validation_model_mode": "off"}),
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(VALIDATION_JOB_KINDS, handler))
        },
    )
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert done["outcome"] == "FAIL"
    assert (done["suggestions"]["result"], done["suggestions"]["failure"]) == (
        "UNAVAILABLE",
        "MODEL_OFF",
    )


@pytest.mark.parametrize("scenario", [SCENARIO.FAKE_CITATION, SCENARIO.MALFORMED])
async def test_an_invalid_suggestion_answer_is_never_shown(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    scenario: SimulatedJudgeScenario,
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT)
    accepted = await _accepted(client, auth, world, creative)

    judge = CountingJudge(scenario)
    await _work(sessions, judge=judge)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert done["outcome"] == "FAIL"
    suggestions = done["suggestions"]
    assert (suggestions["result"], suggestions["failure"], suggestions["items"]) == (
        "UNAVAILABLE",
        "INVALID_ANSWER",
        [],
    )
    assert judge.calls == get_settings().validation_model_max_attempts


async def test_throttling_retries_then_suggestions_are_unavailable(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT)
    accepted = await _accepted(client, auth, world, creative)
    set_id = accepted["text_set_id"]
    await _sql(sessions, "UPDATE jobs SET max_attempts = 2 WHERE id = :id", id=set_id)

    await _work(sessions, SCENARIO.THROTTLED)
    waiting = await _read(client, auth, world, set_id)
    assert (waiting["suggestions"]["state"], waiting["outcome"]) == ("RUNNING", "FAIL")

    due = "UPDATE outbox_events SET available_at = now() - interval '1 second' WHERE job_id = :id"
    await _sql(sessions, due, id=set_id)
    await _work(sessions, SCENARIO.THROTTLED)
    done = await _read(client, auth, world, set_id)

    assert (done["suggestions"]["result"], done["suggestions"]["failure"]) == (
        "UNAVAILABLE",
        "MODEL_UNAVAILABLE",
    )


async def test_an_unchanged_draft_reuses_its_runs_and_suggestions(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT, CLEAN_CAPTION)
    first = await _accepted(client, auth, world, creative)
    judge = CountingJudge()
    await _work(sessions, judge=judge)
    assert judge.calls == 1
    before = await _read(client, auth, world, first["text_set_id"])

    second = await _accepted(client, auth, world, creative)
    assert [f["state"] for f in second["fields"]] == ["SUCCEEDED", "SUCCEEDED"]
    await _work(sessions, judge=judge)
    after = await _read(client, auth, world, second["text_set_id"])

    assert judge.calls == 1
    assert after["outcome"] == before["outcome"] == "FAIL"
    assert after["suggestions"]["items"] == before["suggestions"]["items"] != []


async def test_a_retry_with_the_same_key_returns_the_same_set(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world, caption=CLEAN_CAPTION)
    key = uuid4().hex

    first = await _post(client, auth, world, creative, key=key)
    again = await _post(client, auth, world, creative, key=key)

    assert (first.status_code, again.status_code) == (202, 202)
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["text_set_id"] == first.json()["text_set_id"]
    assert again.json()["fields"] == first.json()["fields"]
    assert await _count_jobs(connection, world) == 3


async def test_the_same_key_with_another_body_is_refused(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await _creative(client, auth, world)
    other = await _creative(client, auth, world, caption=CLEAN_CAPTION)
    key = uuid4().hex
    await _post(client, auth, world, creative, key=key)

    response = await _post(client, auth, world, other, key=key)

    assert response.status_code == 409
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.fixture
def three_active_validations() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "3")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("three_active_validations")
async def test_a_set_is_admitted_whole_or_not_at_all(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    # Brief, caption and the suggestion job: exactly the limit of 3.
    at_limit = await _creative(client, auth, world, caption=CLEAN_CAPTION)
    assert (await _post(client, auth, world, at_limit)).status_code == 202

    # Two more would fit one over: refused, and nothing of it is queued.
    over = await _creative(client, auth, world, prompt=f"{CLEAN_PROMPT} Variant.")
    response = await _post(client, auth, world, over)

    assert response.status_code == 429
    assert response.json()["code"] == "VALIDATION_LIMIT_REACHED"
    assert await _count_jobs(connection, world) == 3


async def test_a_text_set_is_private_to_its_tenant(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await _creative(client, auth, world)
    accepted = await _accepted(client, auth, world, creative)
    path = f"{API}/validations/text-sets/{accepted['text_set_id']}"

    other_tenant = await client.get(path, headers=auth("creator-b", world.b.tenant_id))
    not_member = await client.get(path, headers=auth("creator-b", world.a.tenant_id))
    no_token = await client.get(path)
    post_not_member = await _post(client, auth, world, creative, sub="creator-b")
    post_no_token = await client.post(
        f"{API}/validations/text-sets",
        json={"creative_id": creative["id"], "creative_version": 1},
    )

    assert other_tenant.status_code == 404
    assert (not_member.status_code, post_not_member.status_code) == (403, 403)
    assert (no_token.status_code, post_no_token.status_code) == (401, 401)


async def test_a_text_set_id_is_not_a_validation_run(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await _creative(client, auth, world)
    accepted = await _accepted(client, auth, world, creative)

    response = await client.get(
        f"{API}/validations/{accepted['text_set_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert response.status_code == 404


async def test_neither_role_can_change_a_stored_suggestion(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative = await _creative(client, auth, world)
    await _accepted(client, auth, world, creative)
    await _work(sessions)
    assert await connection.scalar(select(func.count()).select_from(TextSuggestion)) == 1

    # Insert-only, and each role writes only its own table.
    for role, statement in (
        (WORKER_ROLE, "UPDATE text_suggestions SET state = 'READY'"),
        (WORKER_ROLE, "UPDATE text_validation_sets SET creative_version = 2"),
        (APP_ROLE, "UPDATE text_suggestions SET state = 'READY'"),
        (APP_ROLE, "UPDATE text_validation_sets SET creative_version = 2"),
        (
            APP_ROLE,
            "INSERT INTO text_suggestions (id, tenant_id, state, result) "
            "VALUES (gen_random_uuid(), gen_random_uuid(), 'READY', '{}')",
        ),
    ):
        savepoint = await connection.begin_nested()
        await as_role(connection, role)
        with pytest.raises(DBAPIError, match="permission denied for table text_"):
            await connection.execute(text(statement))
        await savepoint.rollback()


# Words to appear inside the image (F64): the third field of a set, between brief and caption.
# S02, S17 and S18 of the text validation scenarios.
S02_IMAGE_TEXT = "Research study for adults with high blood pressure"
S17_IMAGE_TEXT = "Ages 16-80 only. Join our blood pressure study"
# Inside the approved 18 to 75: a person decides (needs review), it is not a fail.
S17_NARROWER_IMAGE_TEXT = "Ages 18-65 only. Join our blood pressure study"
S18_IMAGE_TEXT = "Guaranteed results. $300 for your time"
AGES_CAPTION = (
    "Adults aged 18 to 75 with high blood pressure may be able to take part in a study of an "
    f"investigational treatment for blood pressure. {DISCLOSURE}"
)


async def test_image_text_is_the_second_field_of_a_set(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, caption=AGES_CAPTION, image_text=S02_IMAGE_TEXT)

    accepted = await _accepted(client, auth, world, creative)
    assert [f["input_kind"] for f in accepted["fields"]] == ["brief", "image_text", "text"]
    assert accepted["not_provided"] == []
    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "PASS")
    assert [f["input_kind"] for f in done["fields"]] == ["brief", "image_text", "text"]
    assert done["not_provided"] == []
    assert done["suggestions"]["result"] == "NOT_NEEDED"


async def test_a_draft_without_image_text_lists_it_as_not_provided(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, caption=CLEAN_CAPTION)

    accepted = await _accepted(client, auth, world, creative)
    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert [f["input_kind"] for f in done["fields"]] == ["brief", "text"]
    assert done["not_provided"] == ["image_text"]
    # Nothing is missing that the outcome should count against the draft.
    assert done["outcome"] == "PASS"


async def test_a_wrong_age_range_in_image_text_flags_that_field_only(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, caption=AGES_CAPTION, image_text=S17_IMAGE_TEXT)
    accepted = await _accepted(client, auth, world, creative)

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert done["outcome"] == "FAIL"
    by_kind = {f["input_kind"]: f for f in done["fields"]}
    assert by_kind["brief"]["outcome"] == by_kind["text"]["outcome"] == "PASS"
    assert by_kind["image_text"]["outcome"] == "FAIL"
    assert [x["rule_id"] for x in by_kind["image_text"]["findings"]] == ["REC-08"]
    items = done["suggestions"]["items"]
    assert [(i["input_kind"], i["rule_ids"]) for i in items] == [("image_text", ["REC-08"])] * 2
    assert "16-80" not in items[0]["replacement"]


async def test_a_narrower_age_range_in_image_text_needs_review_and_offers_no_rewrite(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(
        client, auth, world, caption=AGES_CAPTION, image_text=S17_NARROWER_IMAGE_TEXT
    )
    accepted = await _accepted(client, auth, world, creative)

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    assert done["outcome"] == "NEEDS_REVIEW"
    by_kind = {f["input_kind"]: f for f in done["fields"]}
    assert by_kind["brief"]["outcome"] == by_kind["text"]["outcome"] == "PASS"
    assert by_kind["image_text"]["outcome"] == "NEEDS_REVIEW"
    (finding,) = by_kind["image_text"]["findings"]
    assert (finding["rule_id"], finding["needs_human_decision"]) == ("REC-08", True)
    # Rewrites are offered for failed rules only.
    assert done["suggestions"]["items"] == []


async def test_a_promise_and_a_payment_in_image_text_are_both_flagged(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, caption=AGES_CAPTION, image_text=S18_IMAGE_TEXT)
    accepted = await _accepted(client, auth, world, creative)

    await _work(sessions)
    done = await _read(client, auth, world, accepted["text_set_id"])

    by_kind = {f["input_kind"]: f for f in done["fields"]}
    failed = {r["rule_id"] for r in by_kind["image_text"]["rule_results"] if r["result"] == "FAIL"}
    # REC-06 (payment emphasis) is a model-judged rule in this fixture graph; with the model off
    # it fails only in the synthetic graph (tests/test_rules.py asserts all three there).
    assert failed == {"REC-04", "REC-08"}
    assert "REC-07" not in {r["rule_id"] for r in by_kind["image_text"]["rule_results"]}
    # The part that follows: the field gets an option and it reaches the GET (best first).
    kinds = {i["input_kind"] for i in done["suggestions"]["items"]}
    assert "image_text" in kinds


async def test_unchanged_image_text_keeps_its_result_when_a_caption_is_added(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    # Decided 2 Dec: a field whose text and context are unchanged returns its stored result.
    creative = await _creative(client, auth, world, image_text=S02_IMAGE_TEXT)
    await _accepted(client, auth, world, creative)
    await _work(sessions)
    patched = await client.patch(
        f"{API}/creatives/{creative['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": f'"{creative["version"]}"'}),
        json={"caption": AGES_CAPTION},
    )
    assert patched.status_code == 200, patched.text

    second = await _accepted(client, auth, world, patched.json())

    # A reused field is stored again at once; only the caption is queued to be checked.
    states = {f["input_kind"]: f["state"] for f in second["fields"]}
    assert states == {"brief": "SUCCEEDED", "image_text": "SUCCEEDED", "text": "QUEUED"}


async def test_image_text_over_the_draft_limit_is_refused_before_validation(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": CLEAN_PROMPT,
            "image_text": "x" * 301,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )

    assert response.status_code == 422


class ThreeOptionJudge(SimulatedTextJudge):
    # Answers the suggestion step with three options for the first failed field: the first one
    # still breaks a code rule (it keeps "Guaranteed"), so only the other two may come back.
    async def judge(self, request: JudgeRequest) -> JudgeReply:
        if request.purpose != "suggest":
            return await super().judge(request)
        field = request.suggest_fields[0]
        options = [
            f"{field.text} Guaranteed.",
            "A clean option about the study.",
            "Another clean option about the study.",
        ]
        answer = {
            "suggestions": [
                {
                    "input_kind": field.input_kind,
                    "replacement": text,
                    "scope": "WHOLE_FIELD",
                    "rule_ids": list(field.failed_rule_ids),
                    "rationale": "Stub option.",
                }
                for text in options
            ]
        }
        return self._reply(json.dumps(answer), "end_turn")


async def test_three_options_are_stored_and_read_back_best_first_without_the_rule_breaker(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative = await _creative(client, auth, world, RISKY_PROMPT, CLEAN_CAPTION)
    accepted = await _accepted(client, auth, world, creative)

    await _work(sessions, judge=ThreeOptionJudge())
    done = await _read(client, auth, world, accepted["text_set_id"])

    items = done["suggestions"]["items"]
    assert [i["replacement"] for i in items] == [
        "A clean option about the study.",
        "Another clean option about the study.",
    ]
    assert {i["input_kind"] for i in items} == {"brief"}


async def test_a_text_set_made_before_image_text_does_not_read_as_not_provided(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    # An older set has no image_text run, but its version now holds image text: that text was never
    # checked, so it is not "not provided" and the set cannot read as a clean PASS.
    creative = await _creative(client, auth, world, image_text=S02_IMAGE_TEXT)
    accepted = await _accepted(client, auth, world, creative)
    await _work(sessions)
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE text_validation_sets SET field_runs = field_runs - 'image_text' WHERE id = :id",
        {"id": accepted["text_set_id"]},
    )

    done = await _read(client, auth, world, accepted["text_set_id"])

    assert "image_text" not in done["not_provided"]
    assert [f["input_kind"] for f in done["fields"]] == ["brief"]
    assert (done["outcome"], done["is_current"]) == ("NEEDS_REVIEW", False)
