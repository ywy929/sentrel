"""Control tables. Every one is keyed on ``tenant_id`` for row-level security."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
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


class Command(Base):
    """One command to one device: ``pending``, then ``dispatched`` or ``rejected``. Never deleted.

    ``site_id`` is the device's site when the command was created, kept for the lock check and
    the filters. Exactly one issuer column is set.
    """

    __tablename__ = "commands"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "device_id"], ["devices.tenant_id", "devices.id"]),
        CheckConstraint("status IN ('pending', 'dispatched', 'rejected')", name="status"),
        CheckConstraint("transport IN ('broker', 'vendor_api')", name="transport"),
        CheckConstraint(
            "num_nonnulls(issued_by_user_id, issued_by_principal_id, schedule_id) = 1",
            name="issued_by_exactly_one",
        ),
        Index(
            "ix_commands_created_at_pending",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    device_id: Mapped[UUID] = mapped_column()
    site_id: Mapped[UUID] = mapped_column()
    name: Mapped[str] = mapped_column(Text)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    transport: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    retryable: Mapped[bool | None] = mapped_column(Boolean, default=None)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    vendor_ref: Mapped[str | None] = mapped_column(Text, default=None)
    issued_by_user_id: Mapped[UUID | None] = mapped_column(default=None)
    issued_by_principal_id: Mapped[UUID | None] = mapped_column(default=None)
    # Its foreign key to schedules comes with the schedules table.
    schedule_id: Mapped[UUID | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


# A device's command history, newest first.
Index(
    "ix_commands_tenant_id_device_id_created_at",
    Command.tenant_id,
    Command.device_id,
    Command.created_at.desc(),
)
