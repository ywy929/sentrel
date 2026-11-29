from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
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

GatewayKind = Literal["physical", "vendor_cloud", "self_reporting"]
Transport = Literal["broker", "vendor_api"]

EXTERNAL_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$"
"""What a device calls itself: 1 to 100 characters, case-sensitive, no spaces."""


class Gateway(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """What a device reports through. Keyed on ``tenant_id`` for RLS."""

    __tablename__ = "gateways"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "site_id"], ["sites.tenant_id", "sites.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "integration_id"],
            ["vendor_integrations.tenant_id", "vendor_integrations.id"],
        ),
        CheckConstraint(
            "(kind = 'vendor_cloud') = (integration_id IS NOT NULL)",
            name="integration_iff_vendor_cloud",
        ),
        CheckConstraint("kind IN ('physical', 'vendor_cloud', 'self_reporting')", name="kind"),
        CheckConstraint("transport IN ('broker', 'vendor_api')", name="transport"),
        CheckConstraint(
            "(kind = 'vendor_cloud') = (transport = 'vendor_api')", name="kind_transport"
        ),
        Index(
            "uq_gateways_tenant_id_hardware_id_live",
            "tenant_id",
            "hardware_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND hardware_id IS NOT NULL"),
        ),
        Index(
            "ix_gateways_integration_id",
            "integration_id",
            postgresql_where=text("integration_id IS NOT NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    site_id: Mapped[UUID] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    # Where it is on its site's plan, {x, y} in metres; see hierarchy.plan.
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    hardware_id: Mapped[str | None] = mapped_column(Text, default=None)
    # sha256 of the gateway's broker secret; the secret itself is shown once and never stored.
    broker_secret_hash: Mapped[str | None] = mapped_column(Text, default=None)
    broker_secret_issued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # vendor_cloud gateways only: the integration they pull through, and the pull markers.
    integration_id: Mapped[UUID | None] = mapped_column(default=None)
    pull_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_pull_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    consecutive_pull_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    last_pull_error: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), default=None)


class Device(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A device in a zone, reporting through a gateway, described by a device type.

    Every foreign key carries ``tenant_id``, so a device can only point at its own tenant's
    zone, gateway, and type. Keyed on ``tenant_id`` for RLS.
    """

    __tablename__ = "devices"
    __table_args__ = (
        # Target of the composite foreign key from channels.
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "zone_id"], ["zones.tenant_id", "zones.id"]),
        ForeignKeyConstraint(["tenant_id", "gateway_id"], ["gateways.tenant_id", "gateways.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "device_type_id"], ["device_types.tenant_id", "device_types.id"]
        ),
        # Case-sensitive: an external id is whatever the device reports itself as.
        Index(
            "uq_devices_tenant_id_external_id_live",
            "tenant_id",
            "external_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    zone_id: Mapped[UUID] = mapped_column(index=True)
    gateway_id: Mapped[UUID] = mapped_column(index=True)
    device_type_id: Mapped[UUID] = mapped_column(index=True)
    external_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    # Where it is on its site's plan, {x, y} in metres; see hierarchy.plan.
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    in_service: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))


class Channel(IdMixin, Base):
    """One channel of one device, copied from its type and kept in step with it.

    Hard-deleted when the type stops declaring the key. Keyed on ``tenant_id`` for RLS.
    """

    __tablename__ = "channels"
    __table_args__ = (
        UniqueConstraint("device_id", "key"),
        ForeignKeyConstraint(["tenant_id", "device_id"], ["devices.tenant_id", "devices.id"]),
        CheckConstraint(
            "data_type IN ('number', 'integer', 'boolean', 'string')", name="data_type"
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    device_id: Mapped[UUID] = mapped_column()
    key: Mapped[str] = mapped_column(Text)
    data_type: Mapped[str] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
