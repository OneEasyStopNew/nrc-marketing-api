# One post to several channel accounts with one approval and one publish (NRC-68).
# Like POST /publications, the command only records intent; the connector worker sends.

from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response, status

from app.api.deps import CreativeReader, DbSession, IdempotencyKey, PublicationManager, SettingsDep
from app.api.routes.publications import ApprovalGuardDep
from app.core.request_context import request_id_var
from app.schemas.common import ErrorBody
from app.schemas.publication_batches import PublicationBatchCreate, PublicationBatchRead
from app.services import publication_batches

router = APIRouter(tags=["publications"])


@router.post(
    "/publication-batches",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Publish one approved version to several accounts at once",
    description="NRC-68. Takes what POST /publications takes, with channel_account_ids (1 to "
    "10, no repeats, each covered by the approval) instead of channel_account_id. Every account "
    "is checked first, as POST /publications checks one; if any fails, nothing is created and "
    "the answer is 409 PUBLICATION_BATCH_NOT_ALLOWED with details.accounts listing every "
    "failing account (channel_account_id, reason, message), so the user can drop them and send "
    "again. Otherwise it records one normal publication per account in one transaction and "
    "answers with the batch (Location: the batch). Each publication then goes its own way: its "
    "own state, outcome and retry (POST /publications/{id}/retry); a failure on one account "
    "never resends to another. A retry with the same Idempotency-Key and body returns the "
    "original batch with Idempotent-Replayed: true.",
    responses={
        404: {"model": ErrorBody, "description": "Creative not found or not visible."},
        409: {
            "model": ErrorBody,
            "description": "PUBLICATION_BATCH_NOT_ALLOWED (details.accounts: "
            "[{channel_account_id, reason, message, publication_id?}]; reason is a "
            "BatchRefusalReason such as ACCOUNT_NOT_COVERED, or a publication BlockReason such "
            "as APPROVAL_NOT_FRESH), or IDEMPOTENCY_KEY_REUSED.",
        },
    },
)
async def create_publication_batch(
    body: PublicationBatchCreate,
    ctx: PublicationManager,
    db: DbSession,
    settings: SettingsDep,
    guard: ApprovalGuardDep,
    idempotency_key: IdempotencyKey,
    request: Request,
    response: Response,
) -> PublicationBatchRead:
    batch, replayed = await publication_batches.create_batch(
        db,
        ctx,
        body,
        idempotency_key,
        guard=guard,
        settings=settings,
        correlation_id=request_id_var.get() or str(uuid4()),
    )
    response.headers["Location"] = request.app.url_path_for(
        "get_publication_batch", batch_id=str(batch.batch_id)
    )
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return batch


@router.get(
    "/publication-batches/{batch_id}",
    summary="A batch with every publication's current state",
    description="NRC-68. items keep the request order; counts says how many are in each state. "
    "Poll it after POST /publication-batches, or open each publication for its attempts. Only "
    "the publications you can see are listed and counted.",
    responses={
        404: {"model": ErrorBody, "description": "Batch not found or not visible to you."},
    },
)
async def get_publication_batch(
    batch_id: UUID, ctx: CreativeReader, db: DbSession
) -> PublicationBatchRead:
    return await publication_batches.get_batch(db, ctx, batch_id)
