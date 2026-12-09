# One post to several channel accounts with one approval and one publish (NRC-68).
# Contract step: both endpoints answer 501 NOT_IMPLEMENTED until the code lands.

from uuid import UUID

from fastapi import APIRouter, status

from app.api.deps import CreativeReader, IdempotencyKey, PublicationManager
from app.core.errors import FeatureNotAvailableError
from app.schemas.common import ErrorBody
from app.schemas.publication_batches import PublicationBatchCreate, PublicationBatchRead

router = APIRouter(tags=["publications"])

_NOT_BUILT = "Publishing to several accounts at once (NRC-68) is not implemented yet."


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
    "original batch with Idempotent-Replayed: true. Answers 501 NOT_IMPLEMENTED until NRC-68's "
    "code lands.",
    responses={
        404: {"model": ErrorBody, "description": "Creative not found or not visible."},
        409: {
            "model": ErrorBody,
            "description": "PUBLICATION_BATCH_NOT_ALLOWED (details.accounts: "
            "[{channel_account_id, reason, message, publication_id?}]; reason is a "
            "BatchRefusalReason such as ACCOUNT_NOT_COVERED, or a publication BlockReason such "
            "as APPROVAL_NOT_FRESH), or IDEMPOTENCY_KEY_REUSED.",
        },
        501: {"model": ErrorBody, "description": "NOT_IMPLEMENTED until NRC-68's code lands."},
    },
)
async def create_publication_batch(
    body: PublicationBatchCreate,
    ctx: PublicationManager,
    idempotency_key: IdempotencyKey,
) -> PublicationBatchRead:
    raise FeatureNotAvailableError(_NOT_BUILT)


@router.get(
    "/publication-batches/{batch_id}",
    summary="A batch with every publication's current state",
    description="NRC-68. items keep the request order; counts says how many are in each state. "
    "Poll it after POST /publication-batches, or open each publication for its attempts. "
    "Answers 501 NOT_IMPLEMENTED until NRC-68's code lands.",
    responses={
        404: {"model": ErrorBody, "description": "Batch not found or not visible to you."},
        501: {"model": ErrorBody, "description": "NOT_IMPLEMENTED until NRC-68's code lands."},
    },
)
async def get_publication_batch(batch_id: UUID, ctx: CreativeReader) -> PublicationBatchRead:
    raise FeatureNotAvailableError(_NOT_BUILT)
