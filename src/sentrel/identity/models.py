from datetime import datetime
from uuid import UUID

from sqlalchemy import (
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

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin

ROLES = ("admin", "operator", "viewer")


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
        CheckConstraint("role IN ('admin', 'operator', 'viewer')", name="role_valid"),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
