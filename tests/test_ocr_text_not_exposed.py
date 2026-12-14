# Product decision (10 Dec): the text OCR reads from an image may be stored on the image's NRC-8
# run (validation_runs.result.ocr) but is never returned by the API and never logged. These tests
# check the contract for any field that could carry it, then run a validation-only image post end
# to end (report, worker, refresh, reads) and look for the stored text in every response body and
# every log record.

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.main import create_app
from app.models import ValidationRun
from app.models.enums import ValidationInputKind
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from tests.conftest import AuthHeaders, Sessions, World, bind_test_tenant
from tests.validation_only_world import (
    CLEAN,
    CLIENT,
    DISCLOSURE,
    ELIGIBILITY,
    create_client_creative,
    make_rig,
    ocr_of,
    refresh_report,
    request_report,
    run_validation_jobs,
    upload_image,
)

# Words only the image carries: no rule matches them, so no finding quotes them either.
# Letters beyond f only, so a random hex id or checksum in a body can never contain one.
IMAGE_ONLY_LINE = "Sunflower lighthouse morning quartz"
# Keys of the stored OCR entry (app.services.validations.StoredOcr).
STORED_OCR_KEYS = frozenset({"ocr", "low_confidence_words"})


@pytest.fixture
def graph() -> PolicyGraphImport:
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def image_mode_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _property_names(node: object) -> set[str]:
    # Every property name declared anywhere in a JSON schema tree.
    names: set[str] = set()
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            names.update(properties)
        for value in node.values():
            names |= _property_names(value)
    elif isinstance(node, list):
        for value in node:
            names |= _property_names(value)
    return names


def test_no_response_schema_has_a_field_for_the_ocr_text() -> None:
    contract = create_app().openapi()
    schemas = contract["components"]["schemas"]

    assert not {"StoredOcr", "StoredResult"} & set(schemas)
    assert not STORED_OCR_KEYS & _property_names(contract)


async def test_the_stored_ocr_text_is_never_returned_or_logged(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = make_rig(ocr_of(*CLEAN, IMAGE_ONLY_LINE))
    asset = await upload_image(connection, world, rig)
    # A caption too, so the cross-media check reads the image text with it.
    creative = await create_client_creative(
        client, auth, world, [asset], caption=f"{ELIGIBILITY} {DISCLOSURE}"
    )
    headers = auth("creator-a", world.a.tenant_id)

    running = await request_report(client, auth, world, creative)
    await run_validation_jobs(sessions, rig)
    done = await refresh_report(client, auth, world, creative, running["report_id"])
    paths = [f"validation-reports/{done['report_id']}", "", "versions/1"]
    reads = [
        await client.get(f"{CLIENT}/{creative}/{path}".rstrip("/"), headers=headers)
        for path in paths
    ]

    # Stored: the run keeps the text the rules read, and the cross-media check used it.
    await bind_test_tenant(connection, world.a.tenant_id)
    # The image's run (the caption has its own NRC-7 run, with no OCR text).
    image_runs = select(ValidationRun.result).where(
        ValidationRun.input_kind == ValidationInputKind.IMAGE
    )
    [run] = (await connection.execute(image_runs)).scalars().all()
    assert IMAGE_ONLY_LINE in json.dumps(run["ocr"])
    cross = next(c for c in done["components"] if c["component"] == "cross_media")
    assert cross["status"] == "COMPLETED"
    # Never returned and never logged.
    assert all(read.status_code == 200 for read in reads)
    bodies = [json.dumps(running), json.dumps(done), *(read.text for read in reads)]
    for word in IMAGE_ONLY_LINE.split():
        assert all(word not in body for body in bodies), word
        assert word not in caplog.text, word
    assert not STORED_OCR_KEYS & _keys(done)


def _keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        return set(node) | {key for value in node.values() for key in _keys(value)}
    if isinstance(node, list):
        return {key for value in node for key in _keys(value)}
    return set()
