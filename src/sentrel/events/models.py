"""The events table. Keyed on ``tenant_id`` for row-level security; rows are never deleted."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, synonym

from sentrel.db.base import Base


class Event(Base):
    """One event from one device. ``id`` is derived from the content (see ``ingest.event_id``).

    ``site_id`` is the device's site when the event arrived. ``created_at`` is the same column
    as ``received_at``: the shared pager orders and pages on that name.
    """

    __tablename__ = "events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "device_id"], ["devices.tenant_id", "devices.id"]),
        CheckConstraint("source IN ('rest', 'broker', 'vendor')", name="source"),
        CheckConstraint("jsonb_typeof(body) = 'object'", name="body_object"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    device_id: Mapped[UUID] = mapped_column()
    site_id: Mapped[UUID] = mapped_column()
    type: Mapped[str] = mapped_column(Text)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[dict[str, Any]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at = synonym("received_at")


Index("ix_events_tenant_id_device_id_ts", Event.tenant_id, Event.device_id, Event.ts.desc())
Index("ix_events_tenant_id_type_ts", Event.tenant_id, Event.type, Event.ts.desc())
Index("ix_events_tenant_id_site_id_ts", Event.tenant_id, Event.site_id, Event.ts.desc())
