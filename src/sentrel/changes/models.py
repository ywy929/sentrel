"""One row per changed field, and the flags operators put on a device's channels.

Both are keyed on ``tenant_id`` for row-level security. A change row is written in the same
transaction as the change it records, so either both exist or neither does. A flag is keyed
by its device and channel key, not by the channel row: a channel the type stops declaring is
deleted, and its flag must still be readable so it can be cleared.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base
from sentrel.schemas import NOTE_MAX_LENGTH

ENTITIES = ("device", "device_type", "site", "channel_flag")
FLAG_STATES = ("faulty", "uncalibrated")
NOTE_MAX = NOTE_MAX_LENGTH


class Change(Base):
    __tablename__ = "changes"
    __table_args__ = (
        CheckConstraint(f"entity IN {ENTITIES}", name="entity"),
        CheckConstraint("actor_kind IN ('user', 'service')", name="actor_kind"),
        CheckConstraint(f"char_length(note) <= {NOTE_MAX}", name="note_length"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    entity: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[UUID] = mapped_column()
    # The site the change belongs to, for the site filter; none for a device type.
    site_id: Mapped[UUID | None] = mapped_column(default=None)
    field: Mapped[str] = mapped_column(Text)
    before: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True, default=None)
    after: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=True, default=None)
    note: Mapped[str | None] = mapped_column(Text, default=None)
    actor_id: Mapped[UUID] = mapped_column()
    actor_kind: Mapped[str] = mapped_column(Text)
    # clock_timestamp, not now(): rows from two statements of one transaction keep their order.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


Index(
    "ix_changes_tenant_id_entity_id", Change.tenant_id, Change.entity_id, Change.created_at.desc()
)
Index("ix_changes_tenant_id_site_id", Change.tenant_id, Change.site_id, Change.created_at.desc())


class ChannelFlag(Base):
    __tablename__ = "channel_flags"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "device_id"], ["devices.tenant_id", "devices.id"]),
        CheckConstraint(f"state IN {FLAG_STATES}", name="state"),
        CheckConstraint(f"char_length(note) <= {NOTE_MAX}", name="note_length"),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    device_id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_key: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text, default=None)
    set_by_id: Mapped[UUID] = mapped_column()
    set_by_kind: Mapped[str] = mapped_column(Text)
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
