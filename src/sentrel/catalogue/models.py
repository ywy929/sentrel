from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin


class DeviceType(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A kind of device and the channels it reports. Keyed on ``tenant_id`` for RLS."""

    __tablename__ = "device_types"
    __table_args__ = (
        CheckConstraint(
            "reporting_interval_seconds BETWEEN 10 AND 86400", name="reporting_interval_range"
        ),
        CheckConstraint("stale_after_seconds >= 10", name="stale_after_min"),
        CheckConstraint(
            "stale_after_seconds IS NULL OR reporting_interval_seconds IS NULL "
            "OR stale_after_seconds >= reporting_interval_seconds",
            name="stale_after_at_least_interval",
        ),
        CheckConstraint("jsonb_typeof(alarm_rules) = 'array'", name="alarm_rules_array"),
        CheckConstraint("jsonb_typeof(commands) = 'array'", name="commands_array"),
        CheckConstraint("jsonb_typeof(lead) = 'array'", name="lead_array"),
        UniqueConstraint("tenant_id", "id"),
        Index(
            "uq_device_types_tenant_id_name_live",
            "tenant_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    decoder: Mapped[str] = mapped_column(Text, default="passthrough")
    channels: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    # Rule declarations in the API's camelCase shape, like channels.
    alarm_rules: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    # Command declarations in the API's camelCase shape, like alarm_rules.
    commands: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    # Presentation: what kind of equipment, which service it belongs to, and up to three
    # channel keys a console shows first.
    kind: Mapped[str | None] = mapped_column(Text, default=None)
    service: Mapped[str | None] = mapped_column(Text, default=None)
    lead: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    reporting_interval_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    stale_after_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
