"""Evidence for the approval gate (#52): a stored image-validation run, and which pins it clears.

Creates a SYNTHETIC tenant, stores one PNG three times in the versioned media bucket (twice under
asset A's key, so the second is an overwrite with a new version id; once under asset B's key),
validates asset A through the real worker path, and asks `validations.latest_image_outcome`:

- asset A at its stored version: returns the stored run;
- asset B, identical bytes under another asset: returns nothing;
- asset A's id and bytes at the overwritten object's version: returns nothing.

An upload's key is unique (`uq_media_uploads_s3_key`), so another storage version of the same
bytes can only be the same object written again, as here.

Simulator only, so no paid call. A simulated run cannot PASS (the simulated OCR leaves a labelled
coverage gap), so the stored outcome is FAIL or NEEDS_REVIEW. The gate decision is whether a run is
found for this exact pin, not which outcome it has. Prints JSON and exits 1 if any case differs.

The third case is a pin made by changing asset A's version id to the overwritten object's; no
asset or run exists at that version, so it shows the lookup refuses a different version string.

It writes a tenant, rows and three bucket objects and leaves them (no cleanup, no test of its own).
So it only runs against a database named `marketing_evidence_*`, or one named with
`--allow-database <name>` (it must equal the database MIGRATION_DATABASE_URL points at).

Usage (APP_ENV local or dev; MIGRATION_DATABASE_URL owns the database; the versioned bucket comes
from AWS_S3_BUCKET, plus AWS_PROFILE, AWS_REGION, AWS_ENDPOINT_URL_S3 and S3_FORCE_PATH_STYLE
locally):
    IMAGE_VALIDATION_MODE=simulator VALIDATION_MODEL_MODE=simulator \
        uv run python -m scripts.image_outcome_evidence [--allow-database <name>]

Membership-based access is loaded for a synthetic member; no token is minted or accepted.
"""

import argparse
import asyncio
import hashlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from typing import Final
from uuid import UUID, uuid4

import httpx
from PIL import Image, ImageDraw
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.access import TenantContext
from app.auth.tokens import Principal
from app.core.config import OwnerDatabaseSettings, Settings, get_settings
from app.db.session import TenantSession, bind_tenant, create_engine, create_sessionmaker
from app.models.enums import Channel, ExecutionState, Language, PostFormat
from app.schemas.creatives import CreativeCreate
from app.schemas.validations import ValidationCreate, ValidationInputKind, ValidationRunRead
from app.services import creatives, validations
from app.services.storage import ObjectStorage, new_upload_key
from app.services.tenancy import load_tenant_context
from app.services.validations import IMAGE_JOB_KIND, VALIDATION_RUN_EVENT, AssetPin
from app.workers.common import worker_database_url
from app.workers.connector import ImageValidationHandler, JobRunHandler, run_once
from scripts.seed_demo import seed

MEMBER: Final = "synthetic-evidence-creator"
MIME: Final = "image/png"
# Worker passes to wait for the run; one is normally enough.
MAX_WORKER_PASSES: Final = 5
PASS_PAUSE_SECONDS: Final = 1.0
EVIDENCE_DATABASE_PREFIX: Final = "marketing_evidence_"


def _image() -> bytes:
    out = BytesIO()
    picture = Image.new("RGB", (640, 360), (245, 245, 245))
    ImageDraw.Draw(picture).text((20, 20), "[SYNTHETIC] NRC-8 evidence image", fill=(0, 0, 0))
    picture.save(out, format="PNG")
    return out.getvalue()


async def _upload(storage: ObjectStorage, key: str, body: bytes, checksum: str) -> str:
    # The browser's path: a presigned PUT. Returns the stored version id.
    signed = await storage.presigned_put(
        key, content_type=MIME, size_bytes=len(body), checksum_sha256=checksum, expires_in=300
    )
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.put(signed.url, content=body, headers=signed.headers)
    response.raise_for_status()
    version = str(response.headers.get("x-amz-version-id", ""))
    if not version or version == "null":
        raise SystemExit("The bucket returned no version id; enable versioning first.")
    return version


async def _add_asset(
    db: AsyncSession, tenant: UUID, study: UUID, bucket: str, key: str, version: str, image: bytes
) -> UUID:
    # The rows the media worker leaves for an inspected upload (no person shown, so no hold).
    asset_id = uuid4()
    values = {
        "id": asset_id,
        "tenant": tenant,
        "study": study,
        "bucket": bucket,
        "key": key,
        "version": version,
        "mime": MIME,
        "size": len(image),
        "checksum": hashlib.sha256(image).hexdigest(),
        "by": MEMBER,
    }
    await db.execute(
        text(
            "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
            " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
            " upload_url_expires_at, identifiable_person, permitted_channels, created_by)"
            " VALUES (:id, :tenant, :study, 'creative_media', 'READY', 'synthetic-evidence.png',"
            " :mime, :size, :checksum, :bucket, :key, now(), 'no', CAST('{}' AS varchar[]), :by)"
        ),
        values,
    )
    await db.execute(
        text(
            "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, name, bucket, s3_key,"
            " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256,"
            " created_by) VALUES (:id, :tenant, 'uploaded', :id, :study,"
            " 'synthetic-evidence.png', :bucket, :key, :version, :mime, 640, 360, :size,"
            " :checksum, :by)"
        ),
        values,
    )
    return asset_id


async def evidence(settings: Settings, allowed_database: str | None) -> dict[str, object]:
    if (
        settings.image_validation_mode != "simulator"
        or (settings.validation_model_mode) != "simulator"
    ):
        raise SystemExit(
            "Runs only with IMAGE_VALIDATION_MODE and VALIDATION_MODEL_MODE set to simulator."
        )
    target = make_url(OwnerDatabaseSettings().migration_database_url.get_secret_value())
    print(f"Writing to database {target.database} on {target.host}", file=sys.stderr)
    if not (target.database or "").startswith(EVIDENCE_DATABASE_PREFIX) and (
        target.database != allowed_database
    ):
        raise SystemExit(
            f"Refusing to write to {target.database}: use a database named "
            f"{EVIDENCE_DATABASE_PREFIX}* or pass --allow-database {target.database}."
        )
    storage = ObjectStorage(settings)
    if not await storage.versioning_enabled():
        raise SystemExit(f"Bucket {storage.bucket} is not versioned.")

    seeded = await seed("[SYNTHETIC] NRC-8 image evidence", [(MEMBER, ["creator"])])
    tenant, study = UUID(str(seeded["tenant_id"])), UUID(str(seeded["study_id"]))

    image = _image()
    checksum = hashlib.sha256(image).hexdigest()
    key_a, key_b = new_upload_key(MIME), new_upload_key(MIME)
    version_a1 = await _upload(storage, key_a, image, checksum)
    version_a2 = await _upload(storage, key_a, image, checksum)
    version_b = await _upload(storage, key_b, image, checksum)

    owner = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(owner, sync_session_class=TenantSession) as db:
            await bind_tenant(db, tenant)
            bucket = storage.bucket
            asset_a = await _add_asset(db, tenant, study, bucket, key_a, version_a1, image)
            asset_b = await _add_asset(db, tenant, study, bucket, key_b, version_b, image)
            await db.commit()
    finally:
        await owner.dispose()

    app_engine = create_engine(settings)
    worker_engine = create_engine(settings, worker_database_url())
    principal = Principal(sub=MEMBER, username=MEMBER, scopes=frozenset())
    try:
        app_sessions = create_sessionmaker(app_engine)
        async with app_sessions() as db:
            ctx = await load_tenant_context(db, principal, tenant)
            creative, _ = await creatives.create_creative(
                db,
                ctx,
                CreativeCreate(
                    study_id=study,
                    prompt="[SYNTHETIC] Adults with high blood pressure talk with a nurse.",
                    caption="This is a research study. Taking part is voluntary.",
                    language=Language.EN,
                    channel=Channel.FACEBOOK,
                    post_format=PostFormat.FEED_IMAGE,
                ),
                uuid4().hex,
            )
            accepted, _ = await validations.create_validation(
                db,
                ctx,
                ValidationCreate(
                    creative_id=creative.id,
                    creative_version=creative.version,
                    input_kind=ValidationInputKind.IMAGE,
                    asset_id=asset_a,
                ),
                uuid4().hex,
                settings,
            )

        handlers = {
            VALIDATION_RUN_EVENT: JobRunHandler(
                {IMAGE_JOB_KIND: ImageValidationHandler(storage=storage)}
            )
        }
        worker_sessions = create_sessionmaker(worker_engine)
        run: ValidationRunRead | None = None
        events = 0
        for _ in range(MAX_WORKER_PASSES):
            events += await run_once(worker_sessions, {}, None, settings, event_handlers=handlers)
            async with app_sessions() as db:
                ctx = await load_tenant_context(db, principal, tenant)
                run = await validations.get_validation(db, ctx, accepted.validation_run_id)
            if run.state is ExecutionState.SUCCEEDED:
                break
            await asyncio.sleep(PASS_PAUSE_SECONDS)
        if run is None or run.state is not ExecutionState.SUCCEEDED:
            raise SystemExit(
                f"Run {accepted.validation_run_id} did not finish: state "
                f"{None if run is None else run.state.value}, {events} events ran in "
                f"{MAX_WORKER_PASSES} passes."
            )

        async with app_sessions() as db:
            ctx = await load_tenant_context(db, principal, tenant)
            pins = {
                "asset A at its stored version": await _pin(db, ctx, creative.id, asset_a),
                "identical bytes under another asset (B)": await _pin(
                    db, ctx, creative.id, asset_b
                ),
            }
            pins["asset A's bytes at another storage version (overwrite)"] = replace(
                pins["asset A at its stored version"], s3_version_id=version_a2
            )
            cases = []
            for label, pin in pins.items():
                found = await validations.latest_image_outcome(
                    db, tenant, creative.id, creative.version, pin
                )
                cases.append(
                    {
                        "case": label,
                        "asset_id": str(pin.asset_id),
                        "s3_version_id": pin.s3_version_id,
                        "checksum_sha256": pin.checksum_sha256,
                        "gate_sees_run": None if found is None else str(found.validation_run_id),
                        "outcome": None if found is None else found.outcome.value,
                    }
                )
    finally:
        await app_engine.dispose()
        await worker_engine.dispose()

    database = make_url(settings.database_url.get_secret_value())
    expected = [str(accepted.validation_run_id), None, None]
    return {
        "environment": {
            "app_env": settings.app_env,
            "database": f"{database.host}:{database.port}/{database.database}",
            "bucket": storage.bucket,
            "image_validation_mode": settings.image_validation_mode,
            "created_at": datetime.now(UTC).isoformat(),
        },
        "tenant_id": str(tenant),
        "creative_id": str(creative.id),
        "creative_version": creative.version,
        "stored_run": {
            "validation_run_id": str(run.validation_run_id),
            "state": run.state.value,
            "outcome": None if run.outcome is None else run.outcome.value,
            "asset_id": str(asset_a),
            "simulated": True,
        },
        "note": "The last case changes asset A's version id in the pin; no asset or run exists "
        "at that version.",
        "cases": cases,
        "as_expected": [case["gate_sees_run"] for case in cases] == expected,
    }


async def _pin(db: AsyncSession, ctx: TenantContext, creative_id: UUID, asset_id: UUID) -> AssetPin:
    # The pin the gate builds for a creative's image, by the same loader admission uses.
    request = validations.AssetRequest(
        ValidationInputKind.IMAGE, creative_id, asset_id, Channel.FACEBOOK, datetime.now(UTC)
    )
    return await validations.load_asset_pin(db, ctx, request, get_settings())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--allow-database", default=None)
    result = asyncio.run(evidence(get_settings(), parser.parse_args().allow_database))
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["as_expected"] else 1)


if __name__ == "__main__":
    main()
