"""Telemetry tables. Writes go through ``telemetry.ingest`` as SQL; these map them for reads.

Neither table has a foreign key: ``tenant_id`` is copied from the device, and readings outlive
nothing they would point at. Both are keyed on ``tenant_id`` for RLS.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Double, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from sentrel.db.base import Base

ONE_VALUE = "num_nonnulls(val_num, val_bool, val_str) = 1"


class TelemetryRow(Base):
    """One reading of one channel at one instant. Range-partitioned by month on ``ts``."""

    __tablename__ = "telemetry"
    __table_args__ = (
        CheckConstraint(ONE_VALUE, name="one_value"),
        {"postgresql_partition_by": "RANGE (ts)"},
    )

    tenant_id: Mapped[UUID] = mapped_column()
    device_id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_key: Mapped[str] = mapped_column(Text, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    val_num: Mapped[float | None] = mapped_column(Double)
    val_bool: Mapped[bool | None] = mapped_column()
    val_str: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LatestRow(Base):
    """The newest reading of each channel of each device."""

    __tablename__ = "telemetry_latest"
    __table_args__ = (CheckConstraint(ONE_VALUE, name="one_value"),)

    tenant_id: Mapped[UUID] = mapped_column()
    device_id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_key: Mapped[str] = mapped_column(Text, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    val_num: Mapped[float | None] = mapped_column(Double)
    val_bool: Mapped[bool | None] = mapped_column()
    val_str: Mapped[str | None] = mapped_column(Text)
    # Maintained by the set_updated_at() trigger.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
