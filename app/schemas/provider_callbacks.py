# Answers to Meta's and Threads' data deletion callbacks (NRC-13). No personal data in either.

from pydantic import Field

from app.models.data_deletion import DeletionStatus
from app.schemas.common import ApiModel


class DataDeletionAccepted(ApiModel):
    # The exact shape Meta requires from a Data Deletion Request callback.
    url: str = Field(description="Public URL where the person can check the request's status.")
    confirmation_code: str = Field(description="Alphanumeric code Meta shows the person.")


class DataDeletionStatusRead(ApiModel):
    confirmation_code: str
    status: DeletionStatus = Field(
        description="received: being processed. completed: the data is deleted."
    )
