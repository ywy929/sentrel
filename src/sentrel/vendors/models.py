"""Vendor integrations: one tenant's connection to a vendor cloud. Keyed on ``tenant_id`` for RLS.

An integration holds where to call (``base_url``), how often, and a *reference* to its
credential, never the secret itself. Vendor gateways point at an integration.
"""

from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin

CREDENTIAL_REF_PATTERN: Final = r"^[A-Z][A-Z0-9_]{2,63}$"
BASE_URL_MAX_LENGTH: Final = 300
PULL_INTERVAL_MIN: Final = 60
PULL_INTERVAL_MAX: Final = 3600
NAME_UNIQUE: Final = "uq_vendor_integrations_tenant_id_name_live"


class VendorIntegration(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "vendor_integrations"
    __table_args__ = (
        # Target of the composite foreign key from gateways.
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint(
            f"base_url ~ '^https?://' AND char_length(base_url) <= {BASE_URL_MAX_LENGTH}",
            name="base_url",
        ),
        CheckConstraint(
            f"credential_ref IS NULL OR credential_ref ~ '{CREDENTIAL_REF_PATTERN}'",
            name="credential_ref",
        ),
        CheckConstraint(
            f"pull_interval_seconds BETWEEN {PULL_INTERVAL_MIN} AND {PULL_INTERVAL_MAX}",
            name="pull_interval_range",
        ),
        CheckConstraint("status IN ('ok', 'auth_failed')", name="status"),
        Index(
            NAME_UNIQUE,
            "tenant_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    vendor: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    base_url: Mapped[str] = mapped_column(Text)
    credential_ref: Mapped[str | None] = mapped_column(Text, default=None)
    pull_interval_seconds: Mapped[int] = mapped_column(
        Integer, default=300, server_default=text("300")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    status: Mapped[str] = mapped_column(Text, default="ok", server_default=text("'ok'"))
    consecutive_auth_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
