"""Control tables. Every one is keyed on ``tenant_id`` for row-level security."""

from datetime import datetime
from typing import Any, Final, Literal, get_args
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin
from sentrel.devices.models import Transport

# A command's vocabulary. It goes out over its gateway's transport, so it shares that one.
CommandStatus = Literal["pending", "dispatched", "rejected"]
COMMAND_STATUSES: Final[tuple[CommandStatus, ...]] = get_args(CommandStatus)
COMMAND_TRANSPORTS: Final[tuple[Transport, ...]] = get_args(Transport)


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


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
        ForeignKeyConstraint(
            ["tenant_id", "schedule_id"], ["zone_schedules.tenant_id", "zone_schedules.id"]
        ),
        CheckConstraint(f"status IN ({_in(COMMAND_STATUSES)})", name="status"),
        CheckConstraint(f"transport IN ({_in(COMMAND_TRANSPORTS)})", name="transport"),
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
    transport: Mapped[Transport] = mapped_column(Text)
    status: Mapped[CommandStatus] = mapped_column(Text)
    retryable: Mapped[bool | None] = mapped_column(Boolean, default=None)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    vendor_ref: Mapped[str | None] = mapped_column(Text, default=None)
    issued_by_user_id: Mapped[UUID | None] = mapped_column(default=None)
    issued_by_principal_id: Mapped[UUID | None] = mapped_column(default=None)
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


class ControlProfile(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A day's plan for one device type: ``steps`` is ``[{"at": "HH:MM", "command", "params"}]``,
    sorted by ``at``. ``device_type_id`` never changes."""

    __tablename__ = "control_profiles"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "device_type_id"], ["device_types.tenant_id", "device_types.id"]
        ),
        CheckConstraint("jsonb_typeof(steps) = 'array'", name="steps_array"),
        Index(
            "uq_control_profiles_tenant_id_name_live",
            "tenant_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    device_type_id: Mapped[UUID] = mapped_column(index=True)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)


class ZoneSchedule(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """The profile a zone follows: at most one live schedule per zone.

    ``last_boundary_at`` is the schedule tick's own progress marker.
    """

    __tablename__ = "zone_schedules"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "zone_id"], ["zones.tenant_id", "zones.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "profile_id"], ["control_profiles.tenant_id", "control_profiles.id"]
        ),
        Index(
            "uq_zone_schedules_tenant_id_zone_id_live",
            "tenant_id",
            "zone_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    zone_id: Mapped[UUID] = mapped_column()
    profile_id: Mapped[UUID] = mapped_column(index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    last_boundary_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
