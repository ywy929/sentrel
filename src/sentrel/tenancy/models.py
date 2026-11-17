from sqlalchemy import Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin


class Tenant(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """A tenant. Row-level security keys this table on ``id``."""

    __tablename__ = "tenants"
    __table_args__ = (
        Index(
            "uq_tenants_slug_live",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    slug: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
