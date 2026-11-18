from typing import Literal
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin

GatewayKind = Literal["physical", "vendor_cloud", "self_reporting"]
Transport = Literal["broker", "vendor_api"]


class Gateway(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """What a device reports through. Keyed on ``tenant_id`` for RLS."""

    __tablename__ = "gateways"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "site_id"], ["sites.tenant_id", "sites.id"]),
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
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    site_id: Mapped[UUID] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    hardware_id: Mapped[str | None] = mapped_column(Text, default=None)
