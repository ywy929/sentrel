"""Control tables. Every one is keyed on ``tenant_id`` for row-level security."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base


class SiteWriteLockEvent(Base):
    """One call to change a site's write lock, kept even when the flag did not change."""

    __tablename__ = "site_write_lock_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "site_id"], ["sites.tenant_id", "sites.id"]),
        CheckConstraint(
            "(changed_by_user_id IS NULL) <> (changed_by_principal_id IS NULL)",
            name="changed_by_exactly_one",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    site_id: Mapped[UUID] = mapped_column(index=True)
    locked_before: Mapped[bool] = mapped_column(Boolean)
    locked_after: Mapped[bool] = mapped_column(Boolean)
    changed_by_user_id: Mapped[UUID | None] = mapped_column(default=None)
    changed_by_principal_id: Mapped[UUID | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
