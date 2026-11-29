from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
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


class Site(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A physical site. Row-level security keys this table on ``tenant_id``."""

    __tablename__ = "sites"
    __table_args__ = (
        # Target of the composite foreign key from zones: a zone's tenant must be its site's.
        UniqueConstraint("tenant_id", "id"),
        Index(
            "uq_sites_tenant_id_slug_live",
            "tenant_id",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    slug: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text)
    # Commands are refused while true; changed only through the control routes.
    write_locked: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    # The plan's size in metres, {width, height}; see hierarchy.plan.
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)


class Zone(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A zone (freezer, chiller room...) inside a site. Keyed on ``tenant_id`` for RLS."""

    __tablename__ = "zones"
    __table_args__ = (
        # Target of the composite foreign key from devices: a device's tenant must be its zone's.
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "site_id"], ["sites.tenant_id", "sites.id"]),
        Index(
            "uq_zones_site_id_name_live",
            "site_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    site_id: Mapped[UUID] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    # Where the zone is on its site's plan, {x, y, width, height} in metres.
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
