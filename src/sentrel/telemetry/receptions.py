"""The reception log: one row per message a gateway delivered, whatever became of it.

``receptions`` is range-partitioned by month on ``received_at`` and kept for
``partitions.RECEPTION_RETENTION``. Like the telemetry tables it has no foreign keys: a row
records what arrived, and outlives the gateway and device it names. ``tenant_id`` is copied
from the device or gateway the message was resolved to, and RLS keys on it.

A message is identified by ``(gateway_id, message_id, received_at)``; recording the same one
again is a no-op, which is how a redelivery is recognised.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import REAL, CheckConstraint, DateTime, Index, LargeBinary, SmallInteger, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base
from sentrel.telemetry.partitions import ensure_months, month_of

Outcome = Literal["stored", "dropped"]


class ReceptionRow(Base):
    """One received message. Written by ``record_reception``; mapped here for reads."""

    __tablename__ = "receptions"
    __table_args__ = (
        CheckConstraint("char_length(message_id) BETWEEN 1 AND 128", name="message_id_length"),
        CheckConstraint("outcome IN ('stored', 'dropped')", name="outcome"),
        CheckConstraint("(reason IS NOT NULL) = (outcome = 'dropped')", name="reason_when_dropped"),
        CheckConstraint("char_length(detail) <= 200", name="detail_length"),
        Index(
            "ix_receptions_gateway_id_received_at",
            "gateway_id",
            sql_text("received_at DESC"),
        ),
        Index(
            "ix_receptions_device_id_received_at",
            "device_id",
            sql_text("received_at DESC"),
        ),
        Index(
            "ix_receptions_payload_sha256_received_at",
            "payload_sha256",
            sql_text("received_at DESC"),
        ),
        {"postgresql_partition_by": "RANGE (received_at)"},
    )

    tenant_id: Mapped[UUID] = mapped_column()
    gateway_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    device_id: Mapped[UUID | None] = mapped_column()
    external_id: Mapped[str] = mapped_column(Text)
    payload_sha256: Mapped[bytes] = mapped_column(LargeBinary)
    payload_size: Mapped[int] = mapped_column()
    rssi: Mapped[int | None] = mapped_column(SmallInteger)
    snr: Mapped[float | None] = mapped_column(REAL)
    outcome: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    accepted: Mapped[int] = mapped_column(server_default=sql_text("0"))
    duplicates: Mapped[int] = mapped_column(server_default=sql_text("0"))
    dropped_readings: Mapped[dict[str, int]] = mapped_column(
        JSONB, server_default=sql_text("'{}'::jsonb")
    )
    events_inserted: Mapped[int] = mapped_column(server_default=sql_text("0"))
    events_ignored: Mapped[int] = mapped_column(server_default=sql_text("0"))
    events_dropped: Mapped[int] = mapped_column(server_default=sql_text("0"))


@dataclass(frozen=True)
class Reception:
    """What to log about one message. The tenant is passed alongside, not carried here."""

    gateway_id: UUID
    received_at: datetime
    message_id: str
    device_id: UUID | None
    external_id: str
    payload_sha256: bytes
    payload_size: int
    outcome: Outcome
    rssi: int | None = None
    snr: float | None = None
    reason: str | None = None
    detail: str | None = None
    accepted: int = 0
    duplicates: int = 0
    # Count of dropped readings per drop reason.
    dropped_readings: Mapping[str, int] = field(default_factory=dict)
    # What became of the message's events: stored, already stored, left out.
    events_inserted: int = 0
    events_ignored: int = 0
    events_dropped: int = 0


_PRIMARY_KEY = ["gateway_id", "message_id", "received_at"]


async def record_reception(db: AsyncSession, *, tenant_id: UUID, reception: Reception) -> bool:
    """Log ``reception`` for ``tenant_id`` in the caller's transaction ``db``.

    Returns ``False`` when the same message (gateway, message id, received at) is already
    logged; the existing row is left as it was. The month's partition is ensured first, so,
    as with ``partitions.ensure_months``, ``db`` must not have touched ``receptions`` earlier
    in its transaction unless that month is already ensured.
    """
    if reception.received_at.tzinfo is None:
        raise ValueError("received_at must carry a time zone")
    received_at = reception.received_at.astimezone(UTC)
    await ensure_months({month_of(received_at.date())}, "receptions")
    values: dict[str, Any] = {
        "tenant_id": tenant_id,
        "gateway_id": reception.gateway_id,
        "received_at": received_at,
        "message_id": reception.message_id,
        "device_id": reception.device_id,
        "external_id": reception.external_id,
        "payload_sha256": reception.payload_sha256,
        "payload_size": reception.payload_size,
        "rssi": reception.rssi,
        "snr": reception.snr,
        "outcome": reception.outcome,
        "reason": reception.reason,
        "detail": reception.detail,
        "accepted": reception.accepted,
        "duplicates": reception.duplicates,
        "dropped_readings": dict(reception.dropped_readings),
        "events_inserted": reception.events_inserted,
        "events_ignored": reception.events_ignored,
        "events_dropped": reception.events_dropped,
    }
    statement = (
        insert(ReceptionRow)
        .values(values)
        .on_conflict_do_nothing(index_elements=_PRIMARY_KEY)
        .returning(ReceptionRow.gateway_id)
    )
    inserted = await db.execute(statement)
    return inserted.first() is not None
