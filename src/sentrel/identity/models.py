from datetime import datetime
from typing import Final, Literal, get_args
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin, sql_in

Role = Literal["admin", "operator", "viewer"]
ROLES: Final[tuple[Role, ...]] = get_args(Role)


class User(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A person who can sign in. Global table: no row-level security."""

    __tablename__ = "users"
    __table_args__ = (
        Index(
            "uq_users_email_live",
            "email",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    email: Mapped[str] = mapped_column(Text)  # stored normalized (strip, lower)
    password_hash: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    is_platform_admin: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class Membership(IdMixin, Base):
    """A user's role in one tenant. Row-level security keys this table on ``tenant_id``."""

    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id"),
        CheckConstraint(f"role IN ({sql_in(ROLES)})", name="role_valid"),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[Role] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ServicePrincipal(IdMixin, Base):
    """A machine credential in one tenant. Row-level security keys this table on ``tenant_id``.

    Only ``key_prefix`` (the ``sk_<8 hex>`` lookup handle) and the sha256 of the full key are
    stored; the key itself is shown once, at creation.
    """

    __tablename__ = "service_principals"

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    key_prefix: Mapped[str] = mapped_column(Text, unique=True)
    key_hash: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
