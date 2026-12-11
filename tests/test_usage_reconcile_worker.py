# Usage reconciliation worker start-up (NRC-42): off, simulator and a missing key never call
# Higgsfield.

from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.models.enums import ReconciliationStatus
from app.services.usage_reconciliation import RunSummary
from app.workers import usage_reconcile
from app.workers.common import WorkerConfigError


def _never(*_: object) -> None:
    raise AssertionError("no client may be built")


def test_off_by_default_exits_without_building_a_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_reconcile, "get_settings", get_settings)
    monkeypatch.setattr(usage_reconcile, "build_client", _never)

    assert get_settings().usage_reconcile_enabled is False
    usage_reconcile.main()


async def test_simulator_mode_reconciles_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_reconcile, "build_client", _never)
    settings = get_settings().model_copy(
        update={"usage_reconcile_enabled": True, "generation_mode": "simulator"}
    )

    assert await usage_reconcile.run(settings) is None


@pytest.mark.parametrize("key", [None, "", "no-separator"])
def test_live_mode_without_a_usable_key_refuses_to_start(key: str | None) -> None:
    settings = get_settings().model_copy(
        update={
            "generation_mode": "live",
            "higgsfield_api_key": None if key is None else SecretStr(key),
            "higgsfield_secret_id": None,
        }
    )

    with pytest.raises(WorkerConfigError, match="HIGGSFIELD_API_KEY"):
        usage_reconcile.build_client(settings)


def test_a_refusal_to_start_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    live: Settings = get_settings().model_copy(
        update={
            "usage_reconcile_enabled": True,
            "generation_mode": "live",
            "higgsfield_api_key": None,
            "higgsfield_secret_id": None,
        }
    )
    monkeypatch.setattr(usage_reconcile, "get_settings", lambda: live)

    with pytest.raises(SystemExit, match="1"):
        usage_reconcile.main()


@pytest.mark.parametrize(
    ("status", "exits"),
    [(ReconciliationStatus.SUCCEEDED, False), (ReconciliationStatus.FAILED, True)],
)
def test_a_failed_run_exits_1_so_the_cronjob_shows_it(
    monkeypatch: pytest.MonkeyPatch, status: ReconciliationStatus, exits: bool
) -> None:
    enabled: Settings = get_settings().model_copy(update={"usage_reconcile_enabled": True})
    monkeypatch.setattr(usage_reconcile, "get_settings", lambda: enabled)

    async def finished(settings: Settings) -> RunSummary:
        return RunSummary(run_id=uuid4(), status=status, error_code="PROVIDER_UNAVAILABLE")

    monkeypatch.setattr(usage_reconcile, "run", finished)

    if exits:
        with pytest.raises(SystemExit, match="1"):
            usage_reconcile.main()
    else:
        usage_reconcile.main()
