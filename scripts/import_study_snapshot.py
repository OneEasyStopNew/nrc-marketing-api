"""Import one approved study snapshot from a reviewed file, until Study Management exists (NRC-2).

Usage (runs as the database owner, MIGRATION_DATABASE_URL):
    uv run python -m scripts.import_study_snapshot --tenant-id <tenant-uuid> --file snapshot.json

The file names the study in the source system (external_ref), the source version of these facts
(source_ref), and who approved them and when. Each approved claim and required disclosure has a
key that stays the same across source versions; the import stores it as an approval record
(text, language, version, text hash, approved by and when). A wording whose text is unchanged
since an earlier snapshot keeps that record; a changed text gets the next version and this
file's approval. Marketing only stores what the file says: it never
fills in or changes a study fact. The file holds marketing-safe study facts only, never patient
data, and unknown fields are refused.

Each snapshot keeps the title it was approved with (title_source "source"); the study shows the
latest one. Snapshots stored before titles were kept per snapshot have an inferred title
(title_source "inferred", copied from the study by migration 5711036cd794); re-importing such a
snapshot's source version does not compare or change its title. The optional
recruitment_starts_at / recruitment_ends_at are the source's approved recruitment dates (aware
timestamps, half-open window). A date the file leaves out stays unknown (null), never filled in;
leaving out the end gives an open-ended study. An end not after the start is refused.
recruitment_status "closed" is the source's explicit close and wins over the dates.

Results:
    created      a new study, with snapshot version 1
    new_version  the next snapshot version of an existing study
    unchanged    the same source version with the same content, imported again (safe to re-run)

Refused (exit code 2, nothing written):
    - a source version already imported with different content (a source version never changes)
    - a source version older than the latest snapshot (no rollback; import a new source version)
    - synthetic and real snapshots on the same study
    - an invalid file

Snapshots are immutable: existing drafts, validation runs and jobs keep the snapshot they were
created with. A new study is visible to nobody until scripts.grant_access runs for its members
(a study created in the app is given to the tenant's members by the API, NRC-72).

The rules live in app.services.study_import, shared with the API's create, edit and CSV import.
approved_by is the approver named in the file; whoever can use MIGRATION_DATABASE_URL can run
this, so access to that secret is the authorization.
"""

import argparse
import asyncio
import json
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import Tenant
from app.models.enums import StudyRecordedVia
from app.services.study_import import (
    MAX_FILE_BYTES,
    SYNTHETIC_LABEL,
    ImportOutcome,
    ImportResult,
    SnapshotDocument,
    SnapshotFacts,
    SnapshotFileError,
    SnapshotImportRefusedError,
    Wording,
    load_document,
    save_snapshot,
    stored_facts,
)
from scripts.grant_access import UnknownTenantError

__all__ = [
    "MAX_FILE_BYTES",
    "SYNTHETIC_LABEL",
    "ImportOutcome",
    "ImportResult",
    "SnapshotDocument",
    "SnapshotFacts",
    "SnapshotFileError",
    "SnapshotImportRefusedError",
    "UnknownTenantError",
    "Wording",
    "import_snapshot",
    "load_document",
    "main",
    "stored_facts",
]


async def import_snapshot(
    db: AsyncSession, tenant_id: UUID, doc: SnapshotDocument
) -> ImportOutcome:
    """Create the study or add its next snapshot version. The caller commits.

    Raises:
        UnknownTenantError: no tenant has this ID.
        SnapshotImportRefusedError: the import would change, roll back or mix approved snapshots.
    """
    if await db.get(Tenant, tenant_id) is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    return await save_snapshot(db, tenant_id, doc, recorded_via=StudyRecordedVia.SCRIPT)


async def _run(tenant_id: UUID, doc: SnapshotDocument) -> ImportOutcome:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            outcome = await import_snapshot(db, tenant_id, doc)
            await db.commit()
    finally:
        await engine.dispose()
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--file", type=Path, required=True, help="the reviewed snapshot JSON")
    args = parser.parse_args()
    try:
        doc = load_document(args.file.read_bytes())
    except OSError as err:
        parser.error(f"cannot read {args.file}: {err.strerror}")
    except (SnapshotFileError, ValidationError) as err:
        parser.error(f"{args.file} is not a valid snapshot file:\n{err}")
    try:
        outcome = asyncio.run(_run(args.tenant_id, doc))
    except (UnknownTenantError, SnapshotImportRefusedError) as err:
        parser.error(str(err))
    result = {
        "result": outcome.result.value,
        "tenant_id": str(args.tenant_id),
        "study_id": str(outcome.study_id),
        "snapshot_id": str(outcome.snapshot_id),
        "version": outcome.version,
        "is_synthetic": doc.is_synthetic,
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
