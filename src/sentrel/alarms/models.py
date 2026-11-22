"""The alarms table: one row per alarm, open or cleared. Keyed on ``tenant_id`` for RLS.

There is no separate state row. A partial unique index per target kind admits at most one
open (not ``cleared``) alarm per (target, rule); clearing an alarm frees the slot, and the
next raise for that rule inserts a new row. Cleared rows are the history.
"""

from datetime import datetime
from typing import Any, Final, Literal, get_args
from uuid import UUID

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

from sentrel.db.base import Base, IdMixin, TimestampMixin

# The alarm vocabulary. Every route, tool and check constraint takes its values from here.
Kind = Literal["threshold", "silence", "gateway_silence", "feed_failure"]
Status = Literal["active", "acknowledged", "shelved", "cleared"]
Severity = Literal["critical", "major", "minor", "warning"]
ClearReason = Literal["recovered", "manual", "rule_removed", "not_in_service", "target_deleted"]

KINDS: Final[tuple[Kind, ...]] = get_args(Kind)
STATUSES: Final[tuple[Status, ...]] = get_args(Status)
SEVERITIES: Final[tuple[Severity, ...]] = get_args(Severity)
CLEAR_REASONS: Final[tuple[ClearReason, ...]] = get_args(ClearReason)

# Open: raised and not shelved. Uncleared: open or shelved, what every surface counts.
OPEN_STATUSES: Final[tuple[Status, ...]] = ("active", "acknowledged")
UNCLEARED_STATUSES: Final[tuple[Status, ...]] = (*OPEN_STATUSES, "shelved")

THRESHOLD_PREFIX: Final = "threshold:"

# The open-alarm predicates of the two partial unique indexes. raise_or_touch repeats them in
# its ON CONFLICT clause, so they live in one place.
DEVICE_OPEN: Final = "status <> 'cleared' AND device_id IS NOT NULL"
GATEWAY_OPEN: Final = "status <> 'cleared' AND gateway_id IS NOT NULL"


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class Alarm(IdMixin, TimestampMixin, Base):
    __tablename__ = "alarms"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "device_id"], ["devices.tenant_id", "devices.id"]),
        ForeignKeyConstraint(["tenant_id", "gateway_id"], ["gateways.tenant_id", "gateways.id"]),
        CheckConstraint("num_nonnulls(device_id, gateway_id) = 1", name="one_target"),
        CheckConstraint(f"kind IN ({_in(KINDS)})", name="kind"),
        CheckConstraint(
            "(kind = 'threshold' AND rule_key LIKE 'threshold:_%') "
            "OR (kind <> 'threshold' AND rule_key = kind)",
            name="rule_key_matches_kind",
        ),
        CheckConstraint(
            "kind NOT IN ('gateway_silence', 'feed_failure') OR gateway_id IS NOT NULL",
            name="gateway_kinds_have_gateway",
        ),
        CheckConstraint(f"severity IN ({_in(SEVERITIES)})", name="severity"),
        CheckConstraint(f"status IN ({_in(STATUSES)})", name="status"),
        CheckConstraint(f"clear_reason IN ({_in(CLEAR_REASONS)})", name="clear_reason"),
        # Cleared exactly when the clear time and reason are set; cleared_by stays optional
        # (evaluation, the sweep and cascades clear without a person).
        CheckConstraint(
            "(status = 'cleared') = (cleared_at IS NOT NULL) "
            "AND (status = 'cleared') = (clear_reason IS NOT NULL)",
            name="cleared_fields",
        ),
        CheckConstraint(
            "status <> 'acknowledged' OR acknowledged_at IS NOT NULL", name="acknowledged_fields"
        ),
        CheckConstraint("status <> 'shelved' OR shelved_until IS NOT NULL", name="shelved_fields"),
        Index(
            "uq_alarms_device_id_rule_key_open",
            "device_id",
            "rule_key",
            unique=True,
            postgresql_where=text(DEVICE_OPEN),
        ),
        Index(
            "uq_alarms_gateway_id_rule_key_open",
            "gateway_id",
            "rule_key",
            unique=True,
            postgresql_where=text(GATEWAY_OPEN),
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    device_id: Mapped[UUID | None] = mapped_column(default=None)
    gateway_id: Mapped[UUID | None] = mapped_column(default=None)
    rule_key: Mapped[str] = mapped_column(Text)
    kind: Mapped[Kind] = mapped_column(Text)
    severity: Mapped[Severity] = mapped_column(Text)
    status: Mapped[Status] = mapped_column(Text, default="active", server_default=text("'active'"))
    condition: Mapped[str | None] = mapped_column(Text, default=None)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_value: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), default=None)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    acknowledged_by: Mapped[UUID | None] = mapped_column(default=None)
    shelved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    shelved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    shelved_by: Mapped[UUID | None] = mapped_column(default=None)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    cleared_by: Mapped[UUID | None] = mapped_column(default=None)
    clear_reason: Mapped[str | None] = mapped_column(Text, default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)


# The tenant's alarm list: open first by status, newest first.
Index(
    "ix_alarms_tenant_id_status_raised_at",
    Alarm.tenant_id,
    Alarm.status,
    Alarm.raised_at.desc(),
)
