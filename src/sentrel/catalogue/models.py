from typing import Any
from uuid import UUID

from sqlalchemy import ForeignKey, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin


class DeviceType(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A kind of device and the channels it reports. Keyed on ``tenant_id`` for RLS."""

    __tablename__ = "device_types"
    __table_args__ = (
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
