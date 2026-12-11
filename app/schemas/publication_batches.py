# One post to several channel accounts with one approval and one publish (NRC-68).

from datetime import datetime
from enum import StrEnum
from typing import Final, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.publications import PublicationState
from app.schemas.approvals import MAX_APPROVAL_ACCOUNTS
from app.schemas.common import ApiModel
from app.schemas.publications import PublicationRequest, PublicationSummary

MAX_BATCH_ACCOUNTS: Final = MAX_APPROVAL_ACCOUNTS


class PublicationBatchCreate(PublicationRequest):
    """Everything POST /publications takes, with a list of accounts instead of one."""

    channel_account_ids: list[UUID] = Field(
        min_length=1,
        max_length=MAX_BATCH_ACCOUNTS,
        description="The accounts to post to, each covered by the approval. One publication is "
        "created per account, in this order. No repeats.",
    )

    @model_validator(mode="after")
    def _accounts_unique(self) -> Self:
        if len(set(self.channel_account_ids)) != len(self.channel_account_ids):
            raise ValueError("channel_account_ids must not repeat an account")
        return self


class BatchRefusalReason(StrEnum):
    """Batch-only values of details.accounts[].reason in 409 PUBLICATION_BATCH_NOT_ALLOWED. Any
    other value is a publication BlockReason, as in POST /publications (e.g. APPROVAL_NOT_FRESH,
    MEDIA_NOT_INSTAGRAM_READY, ACCOUNT_TOKEN_INVALID)."""

    # Not found, not connected, or not one the caller may publish to.
    ACCOUNT_NOT_AVAILABLE = "ACCOUNT_NOT_AVAILABLE"
    # The approval does not list this account: drop it or get an approval that covers it.
    ACCOUNT_NOT_COVERED = "ACCOUNT_NOT_COVERED"
    # This version already has a live or published publication on the account (publication_id).
    PUBLICATION_EXISTS = "PUBLICATION_EXISTS"


class PublicationBatchRefusal(ApiModel):
    """One item of details.accounts in 409 PUBLICATION_BATCH_NOT_ALLOWED."""

    channel_account_id: UUID
    reason: str = Field(description="A BatchRefusalReason or a publication BlockReason.")
    message: str
    publication_id: UUID | None = Field(
        default=None, description="PUBLICATION_EXISTS only: the existing publication."
    )


class PublicationBatchRead(ApiModel):
    batch_id: UUID
    creative_id: UUID
    creative_version: int
    approval_id: UUID
    created_by: str
    created_at: datetime
    items: list[PublicationSummary] = Field(
        description="One publication per account, in request order. Each has its own state, "
        "version and retry (POST /publications/{id}/retry)."
    )
    counts: dict[PublicationState, int] = Field(
        description="How many items are in each state; every state is listed, zero included."
    )
