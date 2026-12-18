# Who gets a tenant's alert emails (NRC-100).

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AlertRecipient(Base):
    """One address that gets a tenant's alert emails.

    The addresses are personal data: only the connector worker reads them (to send), and an owner
    ops script writes them. marketing_app has no grant on the table, and no route reads it. The
    address is stored in lower case (CHECK), so one address cannot be stored twice in different
    case.
    """

    __tablename__ = "alert_recipients"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Who ran the ops script that added it, as that script was told (not an authenticated login).
    created_by: Mapped[str] = mapped_column(String(128))
