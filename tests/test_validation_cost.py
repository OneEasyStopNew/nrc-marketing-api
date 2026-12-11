# Validation spend caps (NRC-26, Prabhu's go-live caps of 10 Dec 2026): the per-check cap before
# every live model call and OCR page, the spend recorded after it, and the daily budget per
# tenant that POST /validations and POST /text-validation-sets enforce.

from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models.enums import ModelCheckFailure, ValidationSpendPurpose
from app.services import rules
from app.services.providers.base import (
    ProviderConfigError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.ocr import OcrResult, OcrWord, SimulatedOcr, parse_textract
from app.services.providers.text_judge import (
    CLAUDE_SONNET_4_6_MODEL_ID,
    MISTRAL_LARGE_3_MODEL_ID,
    SUPPORTED_BEDROCK_IMAGE_MODEL_IDS,
    SUPPORTED_BEDROCK_JUDGE_MODEL_IDS,
    FallbackTextJudge,
    JudgeReply,
    JudgeRequest,
    SimulatedTextJudge,
    TextJudge,
)
from app.services.providers.validation_cost import (
    MODEL_PRICES,
    TEXTRACT_MODEL_ID,
    CostCappedJudge,
    Reservation,
    SpendEntry,
    ValidationBudgetReachedError,
    ValidationCostLimitError,
    capped_judge,
    capped_ocr,
    estimate_usd_micros,
    ocr_estimate_usd_micros,
)
from app.services.validation_spend import JobSpendLedger
from app.services.validations import JOB_KIND_BY_INPUT, VALIDATION_RUN_EVENT
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    Sessions,
    World,
    as_role,
    bind_test_tenant,
    owner_sql,
)

API = "/v1/marketing"
PROMPT = "Invite adults with high blood pressure to learn about our research study."
# The worst case of a small request on Mistral is far below a cent; on Sonnet 4.6 its 2,000
# output tokens alone cost $0.033.
SMALL = JudgeRequest(
    system="Check the text.",
    user='{"text": "hello"}',
    rule_ids=("R-1",),
    text="hello",
    max_output_tokens=2000,
)


@pytest.fixture
def graph() -> PolicyGraphImport:
    # The synthetic graph: REC-01 to REC-05 are semantic, so the model is asked about them.
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def live_model() -> Iterator[None]:
    # The API queues live jobs (the budget applies only to them); the worker gets fake judges.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "live")
        patch.setenv("BEDROCK_VALIDATION_MODEL_ID", MISTRAL_LARGE_3_MODEL_ID)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@dataclass
class FakeModel:
    # A live (not simulated) model: answers PASS for every rule with the usage it is given, or
    # raises the errors it holds first.
    model_id: str
    input_tokens: int | None = 1000
    output_tokens: int | None = 400
    errors: list[Exception] = field(default_factory=list)
    calls: int = 0
    is_simulated: bool = False

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        results = ",".join(
            f'{{"rule_id": "{rule}", "result": "PASS", "explanation": "ok"}}'
            for rule in request.rule_ids
        )
        return JudgeReply(
            raw=f'{{"results": [{results}]}}',
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            latency_ms=0,
            is_simulated=False,
        )


@dataclass
class Recorded:
    # An in-memory SpendLedger that admits every reservation; entries are the settled calls.
    entries: list[SpendEntry] = field(default_factory=list)
    reserved: list[Reservation] = field(default_factory=list)
    released: list[Reservation] = field(default_factory=list)

    async def reserve(
        self, purpose: ValidationSpendPurpose, model_id: str, estimate_usd_micros: int
    ) -> Reservation:
        reservation = Reservation(uuid4(), purpose, model_id, estimate_usd_micros)
        self.reserved.append(reservation)
        return reservation

    async def settle(self, reservation: Reservation, entry: SpendEntry) -> None:
        self.entries.append(entry)

    async def release(self, reservation: Reservation) -> None:
        self.released.append(reservation)


def _micros(usd: str) -> int:
    return int(Decimal(usd) * 1_000_000)


# ---- The price table and the per-check cap (no database).


def test_every_supported_judge_and_image_model_has_a_price() -> None:
    # A model without a price is refused at every call, so a supported one must have one.
    assert (
        set(MODEL_PRICES) >= SUPPORTED_BEDROCK_JUDGE_MODEL_IDS | SUPPORTED_BEDROCK_IMAGE_MODEL_IDS
    )


def test_the_go_live_defaults_are_prabhus_caps() -> None:
    fields = Settings.model_fields
    assert fields["validation_max_cost_usd_per_check"].default == Decimal("0.05")
    assert fields["validation_daily_budget_usd_per_tenant"].default == Decimal(15)
    assert fields["video_validation_max_cost_usd_per_minute"].default == Decimal("0.50")


async def test_an_over_cap_estimate_is_refused_without_calling_the_model() -> None:
    model = FakeModel(CLAUDE_SONNET_4_6_MODEL_ID)
    recorded = Recorded()
    judge = CostCappedJudge(model, _micros("0.03"), recorded)

    with pytest.raises(ValidationCostLimitError, match="above the per-check cost cap"):
        await judge.judge(SMALL)

    assert (model.calls, recorded.entries) == (0, [])


async def test_a_model_without_a_price_is_never_called() -> None:
    model = FakeModel("unpriced.model-v1")
    recorded = Recorded()

    with pytest.raises(ValidationCostLimitError, match="No price is known"):
        await CostCappedJudge(model, _micros("1"), recorded).judge(SMALL)

    assert (model.calls, recorded.entries) == (0, [])


async def test_an_under_cap_call_goes_through_and_records_the_cost_from_its_usage() -> None:
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, input_tokens=2000, output_tokens=700)
    recorded = Recorded()

    reply = await CostCappedJudge(model, _micros("0.05"), recorded).judge(SMALL)

    assert (reply.model_id, model.calls) == (MISTRAL_LARGE_3_MODEL_ID, 1)
    # 2,000 x $0.50/M + 700 x $1.50/M = $0.00205.
    assert recorded.entries == [
        SpendEntry(
            purpose=ValidationSpendPurpose.JUDGE,
            model_id=MISTRAL_LARGE_3_MODEL_ID,
            estimate_usd_micros=estimate_usd_micros(MISTRAL_LARGE_3_MODEL_ID, SMALL) or -1,
            cost_usd_micros=2050,
            usage_reported=True,
            input_tokens=2000,
            output_tokens=700,
        )
    ]


async def test_a_reply_without_usage_records_the_worst_case() -> None:
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, input_tokens=None, output_tokens=None)
    recorded = Recorded()

    await CostCappedJudge(model, _micros("0.05"), recorded).judge(SMALL)

    (entry,) = recorded.entries
    assert entry.cost_usd_micros == entry.estimate_usd_micros > 0
    assert entry.usage_reported is False


async def test_a_timed_out_call_records_the_worst_case_because_it_may_be_billed() -> None:
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, errors=[ProviderUnavailableError("timeout")])
    recorded = Recorded()

    with pytest.raises(ProviderUnavailableError):
        await CostCappedJudge(model, _micros("0.05"), recorded).judge(SMALL)

    (entry,) = recorded.entries
    assert (entry.cost_usd_micros, entry.usage_reported) == (entry.estimate_usd_micros, False)


async def test_the_fallback_model_is_priced_and_recorded_at_its_own_rate() -> None:
    primary = FakeModel(MISTRAL_LARGE_3_MODEL_ID, errors=[ProviderConfigError("retired")])
    fallback = FakeModel(CLAUDE_SONNET_4_6_MODEL_ID, input_tokens=2000, output_tokens=700)
    recorded = Recorded()
    judge = capped_judge(FallbackTextJudge(primary, fallback), _micros("0.05"), recorded)
    assert judge is not None

    reply = await judge.judge(SMALL)

    assert (reply.model_id, primary.calls, fallback.calls) == (CLAUDE_SONNET_4_6_MODEL_ID, 1, 1)
    # Sonnet 4.6 on a us. profile: 2,000 x $3.30/M + 700 x $16.50/M = $0.01815.
    (entry,) = recorded.entries
    assert (entry.model_id, entry.cost_usd_micros) == (CLAUDE_SONNET_4_6_MODEL_ID, 18_150)
    assert entry.estimate_usd_micros == estimate_usd_micros(CLAUDE_SONNET_4_6_MODEL_ID, SMALL)


async def test_a_fallback_above_the_cap_is_refused_even_when_the_first_model_fits() -> None:
    # $0.03 fits Mistral's worst case of SMALL, not Sonnet's ($0.033 in output alone).
    primary = FakeModel(MISTRAL_LARGE_3_MODEL_ID, errors=[ProviderConfigError("retired")])
    fallback = FakeModel(CLAUDE_SONNET_4_6_MODEL_ID)
    judge = capped_judge(FallbackTextJudge(primary, fallback), _micros("0.03"), Recorded())
    assert judge is not None

    with pytest.raises(ValidationCostLimitError):
        await judge.judge(SMALL)

    assert (primary.calls, fallback.calls) == (1, 0)


def test_simulated_judges_and_ocr_are_never_capped() -> None:
    judge = SimulatedTextJudge()
    ocr = SimulatedOcr()

    assert capped_judge(judge, 0, Recorded()) is judge
    assert capped_ocr(ocr, 0, Recorded()) is ocr


@dataclass
class FakeOcr:
    engine_version: str = "test-ocr"
    is_simulated: bool = False
    reads: int = 0

    async def read(self, image: bytes) -> OcrResult:
        self.reads += 1
        word = OcrWord("Join", (0.1, 0.1, 0.2, 0.2), 99.0)
        return OcrResult(lines=((word,),), engine_version=self.engine_version, pages=1)


async def test_an_ocr_page_is_capped_and_recorded_per_page() -> None:
    inner = FakeOcr()
    recorded = Recorded()
    ocr = capped_ocr(inner, _micros("0.05"), recorded)
    assert ocr is not None

    await ocr.read(b"image")

    # $1.50 per 1,000 pages.
    (entry,) = recorded.entries
    assert (entry.purpose, entry.model_id, entry.pages, entry.cost_usd_micros) == (
        ValidationSpendPurpose.OCR,
        TEXTRACT_MODEL_ID,
        1,
        1500,
    )
    refused = capped_ocr(FakeOcr(), ocr_estimate_usd_micros() - 1, Recorded())
    assert refused is not None
    with pytest.raises(ValidationCostLimitError):
        await refused.read(b"image")


def test_textract_page_count_is_read_from_the_response() -> None:
    assert parse_textract({"Blocks": [], "DocumentMetadata": {"Pages": 2}}).pages == 2
    assert parse_textract({"Blocks": []}).pages == 1


# ---- The worker: a live validation job.


def _worker_settings(**update: Any) -> Settings:
    return get_settings().model_copy(update={"validation_model_mode": "live", **update})


async def _work(sessions: Sessions, model: TextJudge, settings: Settings) -> None:
    handler = ValidationJobHandler(judge=model)
    await run_once(
        sessions,
        {},
        None,
        settings,
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(JOB_KIND_BY_INPUT.values(), handler))
        },
    )


async def _creative(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    study: UUID,
    sub: str = "creator-a",
) -> Any:
    response = await client.post(
        f"{API}/creatives",
        headers=auth(sub, tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(study),
            "prompt": PROMPT,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _validate(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: Any
) -> httpx.Response:
    return await client.post(
        f"{API}/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": creative["version"],
            "input_kind": "brief",
        },
    )


async def _queued(client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> str:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    response = await _validate(client, auth, world, creative)
    assert response.status_code == 202, response.text
    run_id: str = response.json()["validation_run_id"]
    return run_id


async def _stored(client: httpx.AsyncClient, auth: AuthHeaders, world: World, run_id: str) -> Any:
    response = await client.get(
        f"{API}/validations/{run_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _spend_rows(connection: AsyncConnection, tenant_id: UUID) -> list[Any]:
    return await owner_sql(
        connection,
        tenant_id,
        "SELECT job_id, purpose, model_id, cost_usd_micros, usage_reported, state"
        " FROM validation_spend",
    )


async def test_a_live_job_over_the_cap_needs_review_and_never_calls_the_model(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    run_id = await _queued(client, auth, world)
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID)

    await _work(sessions, model, _worker_settings(validation_max_cost_usd_per_check=Decimal(0)))
    done = await _stored(client, auth, world, run_id)

    assert model.calls == 0
    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "NEEDS_REVIEW")
    reasons = {r["reason"] for r in done["rule_results"] if r["result"] == "UNABLE_TO_ASSESS"}
    assert reasons == {
        rules.MODEL_CHECK_FAILED.format(failure=ModelCheckFailure.VALIDATION_COST_LIMIT)
    }
    assert await _spend_rows(connection, world.a.tenant_id) == []


async def test_a_live_job_under_the_cap_records_its_cost_for_its_tenant_only(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    run_id = await _queued(client, auth, world)
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, input_tokens=2000, output_tokens=700)

    await _work(sessions, model, _worker_settings())
    done = await _stored(client, auth, world, run_id)

    assert model.calls >= 1
    assert done["state"] == "SUCCEEDED"
    rows = await _spend_rows(connection, world.a.tenant_id)
    assert {(str(r.job_id), r.purpose, r.model_id, r.cost_usd_micros) for r in rows} == {
        (run_id, "judge", MISTRAL_LARGE_3_MODEL_ID, 2050)
    }
    assert len(rows) == model.calls
    assert {r.state for r in rows} == {"settled"}
    # Forced RLS: as the API's role, the other tenant sees none of them.
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.b.tenant_id)
    assert (await connection.execute(text("SELECT count(*) FROM validation_spend"))).scalar() == 0
    await bind_test_tenant(connection, world.a.tenant_id)
    assert (await connection.execute(text("SELECT count(*) FROM validation_spend"))).scalar() == (
        len(rows)
    )


async def test_a_simulated_job_records_no_spend_and_is_never_capped(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    run_id = await _queued(client, auth, world)
    settings = get_settings().model_copy(
        update={"validation_model_mode": "simulator", "validation_max_cost_usd_per_check": 0}
    )
    handler = ValidationJobHandler(judge=SimulatedTextJudge())
    await run_once(
        sessions,
        {},
        None,
        settings,
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(JOB_KIND_BY_INPUT.values(), handler))
        },
    )
    done = await _stored(client, auth, world, run_id)

    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "PASS")
    assert await _spend_rows(connection, world.a.tenant_id) == []


@pytest.mark.parametrize("statement", ["INSERT", "UPDATE", "DELETE"])
async def test_the_api_role_can_only_read_spend(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    statement: str,
) -> None:
    await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    job_id = await _seed_spend(connection, world.a.tenant_id, _micros("1"))
    sql = {
        "INSERT": (
            "INSERT INTO validation_spend (id, tenant_id, job_id, purpose, model_id,"
            " estimate_usd_micros, cost_usd_micros, usage_reported, state)"
            " VALUES (gen_random_uuid(), :t, :j, 'judge', 'm', 0, 0, true, 'settled')"
        ),
        "UPDATE": "UPDATE validation_spend SET cost_usd_micros = 0",
        "DELETE": "DELETE FROM validation_spend",
    }[statement]
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    savepoint = await connection.begin_nested()
    with pytest.raises(ProgrammingError, match="permission denied"):
        await connection.execute(text(sql), {"t": world.a.tenant_id, "j": job_id})
    await savepoint.rollback()

    assert (await connection.execute(text("SELECT count(*) FROM validation_spend"))).scalar() == 1


async def test_spend_records_are_forced_row_level_security_tables(
    connection: AsyncConnection, world: World
) -> None:
    rows = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT c.relrowsecurity, c.relforcerowsecurity,"
        " (SELECT count(*) FROM pg_policies p WHERE p.tablename = 'validation_spend'"
        " AND p.policyname = 'tenant_isolation') AS policies,"
        " has_table_privilege('marketing_worker', 'validation_spend', 'UPDATE') AS worker_update,"
        " has_table_privilege('marketing_worker', 'validation_spend', 'DELETE') AS worker_delete"
        " FROM pg_class c WHERE c.relname = 'validation_spend'",
    )

    assert [tuple(row) for row in rows] == [(True, True, 1, False, False)]
    # The worker settles a reservation, so it may update what settling writes and nothing else.
    columns = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT a.attname,"
        " has_column_privilege('marketing_worker', 'validation_spend', a.attname, 'UPDATE') AS w,"
        " has_column_privilege('marketing_app', 'validation_spend', a.attname, 'UPDATE') AS api"
        " FROM pg_attribute a WHERE a.attrelid = 'validation_spend'::regclass AND a.attnum > 0"
        " AND NOT a.attisdropped",
    )
    assert {row.attname for row in columns if row.w} == {
        "state",
        "model_id",
        "input_tokens",
        "output_tokens",
        "pages",
        "cost_usd_micros",
        "usage_reported",
        "settled_at",
    }
    assert not any(row.api for row in columns)


# ---- The daily budget per tenant (API admission).


async def _seed_spend(connection: AsyncConnection, tenant_id: UUID, cost_usd_micros: int) -> UUID:
    # A finished live job on the tenant's first creative version and one settled spend row for
    # it, written as the owner.
    job_id = await _seed_job(connection, tenant_id)
    await owner_sql(
        connection,
        tenant_id,
        "INSERT INTO validation_spend (id, tenant_id, job_id, purpose, model_id,"
        " estimate_usd_micros, cost_usd_micros, usage_reported, state)"
        " VALUES (gen_random_uuid(), :t, :j, 'judge', :m, :c, :c, true, 'settled')",
        {"t": tenant_id, "j": job_id, "m": MISTRAL_LARGE_3_MODEL_ID, "c": cost_usd_micros},
    )
    return job_id


async def _seed_job(connection: AsyncConnection, tenant_id: UUID) -> UUID:
    # A finished brief job on the tenant's first creative version, written as the owner.
    job_id = uuid4()
    await owner_sql(
        connection,
        tenant_id,
        "INSERT INTO jobs (id, tenant_id, kind, creative_id, creative_version, study_snapshot_id,"
        " study_snapshot_version, state, attempt_count, max_attempts, deadline_at, created_by)"
        " SELECT :j, v.tenant_id, 'brief_validation', v.creative_id, v.version,"
        " v.study_snapshot_id, s.version, 'SUCCEEDED', 0, 1, now(), 'creator-a'"
        " FROM creative_versions v JOIN study_snapshots s"
        " ON s.tenant_id = v.tenant_id AND s.id = v.study_snapshot_id"
        " WHERE v.tenant_id = :t LIMIT 1",
        {"j": job_id, "t": tenant_id},
    )
    return job_id


async def test_a_validation_past_the_daily_budget_is_refused_until_the_spend_is_a_day_old(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    # $15 budget: $14.96 spent plus one new job's $0.05 worst case passes it.
    await _seed_spend(connection, world.a.tenant_id, _micros("14.96"))

    refused = await _validate(client, auth, world, creative)

    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "VALIDATION_DAILY_BUDGET_REACHED"
    assert refused.json()["retryable"] is True

    # The next day: the spend has left the rolling 24-hour window.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE validation_spend SET created_at = now() - interval '24 hours 1 minute'",
    )
    accepted = await _validate(client, auth, world, creative)

    assert accepted.status_code == 202, accepted.text


async def test_spend_just_under_the_budget_still_admits_a_validation(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    await _seed_spend(connection, world.a.tenant_id, _micros("14.95"))

    assert (await _validate(client, auth, world, creative)).status_code == 202


async def test_another_tenants_spend_never_counts_against_the_budget(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    await _creative(client, auth, world.b.tenant_id, world.b.study_id, "creator-b")
    await _seed_spend(connection, world.b.tenant_id, _micros("100"))

    assert (await _validate(client, auth, world, creative)).status_code == 202


async def test_a_text_set_past_the_daily_budget_queues_nothing(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    # A set queues the brief and the suggestion job: $0.10 worst case on $14.95 spent.
    await _seed_spend(connection, world.a.tenant_id, _micros("14.95"))

    response = await client.post(
        f"{API}/validations/text-sets",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": creative["id"], "creative_version": creative["version"]},
    )

    assert response.status_code == 429, response.text
    assert response.json()["code"] == "VALIDATION_DAILY_BUDGET_REACHED"
    queued = await owner_sql(connection, world.a.tenant_id, "SELECT count(*) AS n FROM jobs")
    assert queued[0].n == 1  # only the seeded job


async def test_simulator_mode_is_never_refused_for_the_budget(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creative = await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    await _seed_spend(connection, world.a.tenant_id, _micros("100"))
    monkeypatch.setenv("VALIDATION_MODEL_MODE", "simulator")
    get_settings.cache_clear()

    assert (await _validate(client, auth, world, creative)).status_code == 202


# ---- The per-call reservation: every paid call reserves its worst case before it is made.


def _ledger(
    sessions: Sessions, tenant_id: UUID, job_id: UUID, *, cap: int, budget: int
) -> JobSpendLedger:
    return JobSpendLedger(sessions, tenant_id, job_id, cap_usd_micros=cap, budget_usd_micros=budget)


async def _job_rows(connection: AsyncConnection, tenant_id: UUID, job_id: UUID) -> list[Any]:
    return await owner_sql(
        connection,
        tenant_id,
        "SELECT state, estimate_usd_micros, cost_usd_micros, settled_at IS NOT NULL AS done"
        " FROM validation_spend WHERE job_id = :j",
        {"j": job_id},
    )


async def _window_total(connection: AsyncConnection, tenant_id: UUID) -> int:
    rows = await owner_sql(
        connection,
        tenant_id,
        "SELECT coalesce(sum(cost_usd_micros), 0) AS total FROM validation_spend"
        " WHERE tenant_id = :t AND created_at >= now() - interval '24 hours'",
        {"t": tenant_id},
    )
    return int(rows[0].total)


async def test_a_fallback_that_would_pass_the_budget_is_never_called(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    run_id = await _queued(client, auth, world)
    await _seed_spend(connection, world.a.tenant_id, _micros("14.90"))
    # $0.02 of the budget left: Mistral's worst case (well under a cent) fits, Sonnet 4.6's
    # doesn't ($0.033 for the 2,000 output tokens alone). A $1 cap keeps the per-check cap
    # out of it.
    settings = _worker_settings(
        validation_max_cost_usd_per_check=Decimal(1),
        validation_daily_budget_usd_per_tenant=Decimal("14.92"),
    )
    primary = FakeModel(MISTRAL_LARGE_3_MODEL_ID, errors=[ProviderConfigError("retired")] * 5)
    fallback = FakeModel(CLAUDE_SONNET_4_6_MODEL_ID)

    await _work(sessions, FallbackTextJudge(primary, fallback), settings)
    done = await _stored(client, auth, world, run_id)

    assert primary.calls >= 1
    assert fallback.calls == 0
    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "NEEDS_REVIEW")
    reasons = {r["reason"] for r in done["rule_results"] if r["result"] == "UNABLE_TO_ASSESS"}
    assert reasons == {
        rules.MODEL_CHECK_FAILED.format(failure=ModelCheckFailure.VALIDATION_DAILY_BUDGET_REACHED)
    }
    # The retired first model billed nothing, so its reservation was released; the refused
    # fallback left no row.
    rows = await _job_rows(connection, world.a.tenant_id, UUID(run_id))
    assert {(r.state, r.cost_usd_micros, r.done) for r in rows} == {("released", 0, True)}
    assert await _window_total(connection, world.a.tenant_id) == _micros("14.90")


async def test_the_per_check_cap_counts_every_call_of_the_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    job_id = await _seed_job(connection, world.a.tenant_id)
    other_job_id = await _seed_job(connection, world.a.tenant_id)
    estimate = estimate_usd_micros(MISTRAL_LARGE_3_MODEL_ID, SMALL)
    assert estimate is not None
    # One call fits the cap on its own; two together don't. No usage reported: each call is
    # settled at its worst case.
    cap = estimate * 3 // 2
    budget = _micros("15")
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, input_tokens=None, output_tokens=None)
    ledger = _ledger(sessions, world.a.tenant_id, job_id, cap=cap, budget=budget)
    judge = CostCappedJudge(model, cap, ledger)

    await judge.judge(SMALL)
    with pytest.raises(ValidationCostLimitError, match="past the per-check cost cap"):
        await judge.judge(SMALL)

    assert model.calls == 1
    rows = await _job_rows(connection, world.a.tenant_id, job_id)
    assert [(r.state, r.cost_usd_micros) for r in rows] == [("settled", estimate)]
    # Another job of the same tenant has a cap of its own.
    other_ledger = _ledger(sessions, world.a.tenant_id, other_job_id, cap=cap, budget=budget)
    await CostCappedJudge(model, cap, other_ledger).judge(SMALL)
    assert model.calls == 2


@pytest.mark.parametrize(
    ("error", "state", "billed"),
    [
        (ProviderRateLimitedError("throttled"), "released", False),
        (ProviderRejectedError("bad request"), "released", False),
        (ProviderConfigError("access denied"), "released", False),
        (ProviderUnavailableError("timed out"), "settled", True),
        (RuntimeError("unexpected"), "settled", True),
    ],
)
async def test_a_failed_call_releases_or_settles_its_reservation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    error: Exception,
    state: str,
    billed: bool,
) -> None:
    # Refused before any billable work: released to zero. Anything that may have been billed:
    # settled at the worst case. Never left reserved.
    await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    job_id = await _seed_job(connection, world.a.tenant_id)
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, errors=[error])
    cap = _micros("0.05")
    ledger = _ledger(sessions, world.a.tenant_id, job_id, cap=cap, budget=_micros("15"))

    with pytest.raises(type(error), match=str(error)):
        await CostCappedJudge(model, cap, ledger).judge(SMALL)

    (row,) = await _job_rows(connection, world.a.tenant_id, job_id)
    assert (row.state, row.done) == (state, True)
    assert row.cost_usd_micros == (row.estimate_usd_micros if billed else 0)


async def test_calls_stop_at_the_daily_budget_and_spend_never_passes_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    await _creative(client, auth, world.a.tenant_id, world.a.study_id)
    await _creative(client, auth, world.b.tenant_id, world.b.study_id, "creator-b")
    # Another tenant's spend never counts.
    await _seed_spend(connection, world.b.tenant_id, _micros("100"))
    estimate = estimate_usd_micros(MISTRAL_LARGE_3_MODEL_ID, SMALL)
    assert estimate is not None
    budget = estimate * 3 + estimate // 2
    cap = _micros("0.05")
    model = FakeModel(MISTRAL_LARGE_3_MODEL_ID, input_tokens=None, output_tokens=None)
    refused = 0

    for _ in range(5):
        job_id = await _seed_job(connection, world.a.tenant_id)
        ledger = _ledger(sessions, world.a.tenant_id, job_id, cap=cap, budget=budget)
        try:
            await CostCappedJudge(model, cap, ledger).judge(SMALL)
        except ValidationBudgetReachedError:
            refused += 1

    assert (model.calls, refused) == (3, 2)
    assert await _window_total(connection, world.a.tenant_id) == estimate * 3 <= budget
