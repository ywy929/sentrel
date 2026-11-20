"""Threshold evaluation: a device's rules against its committed latest values.

Called after every ingest that stored something (REST and broker lanes), for every device of
a type whose rules or channels a PATCH changed, in the caller's transaction.

**Locking.** The device's alarm lock is taken first, before anything is read, so the read and
the writes are one step for this device: two transactions evaluating one device take turns,
and the second reads the latest values the first committed. Everything read here is a plain
read (no row lock); the alarm writes take ``FOR KEY SHARE`` on the device through the foreign
key and nothing stronger, as the store's lock-order rule requires. Callers take their row
locks (the type ``FOR SHARE`` or ``FOR UPDATE``, the latest-value rows through the upsert)
before calling this.

Under the lock the device is re-read: a device deleted or taken out of service while this
transaction waited has had its alarms cleared by that transaction, and nothing is raised.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.models import THRESHOLD_PREFIX, Alarm
from sentrel.alarms.rules import AlarmRuleSpec, ParsedCondition, matches, parse_condition
from sentrel.alarms.store import clear_open, lock_target, raise_or_touch
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import ChannelSpec, DataType
from sentrel.devices.models import Device
from sentrel.telemetry.models import LatestRow
from sentrel.telemetry.values import from_columns

_rules_adapter: TypeAdapter[list[AlarmRuleSpec]] = TypeAdapter(list[AlarmRuleSpec])
_channels_adapter: TypeAdapter[list[ChannelSpec]] = TypeAdapter(list[ChannelSpec])


@dataclass(frozen=True)
class ThresholdOutcome:
    raised: int = 0
    touched: int = 0
    cleared: int = 0
    skipped: int = 0  # rules with no latest value (or none usable) behind them


@dataclass(frozen=True)
class _Rule:
    key: str
    condition: str
    severity: str
    parsed: ParsedCondition
    data_type: DataType


def _usable_rules(rules: list[AlarmRuleSpec], channels: list[ChannelSpec]) -> list[_Rule]:
    """The rules that parse against a declared numeric or boolean channel. Rules are checked
    when they are written, so this drops nothing in practice; it keeps a bad row from failing
    an ingest."""
    by_key = {c.key: c.data_type for c in channels}
    usable = []
    for rule in rules:
        try:
            parsed = parse_condition(rule.condition)
        except ValueError:
            continue
        data_type = by_key.get(parsed.channel)
        if data_type is not None and data_type != "string":
            usable.append(_Rule(rule.key, rule.condition, rule.severity, parsed, data_type))
    return usable


def _value(rule: _Rule, row: LatestRow | None) -> float | int | bool | None:
    """The latest value the rule compares, or None: read exactly as the telemetry API reads it
    (``from_columns``). A value in the wrong column (the channel's data type changed), or a
    non-integral number under an integer channel, counts as no value."""
    if row is None:
        return None
    value = from_columns(row.val_num, row.val_bool, row.val_str, rule.data_type)
    return None if isinstance(value, str) else value


async def evaluate_device(db: AsyncSession, *, device: Device, now: datetime) -> ThresholdOutcome:
    """Raise, touch or clear the device's threshold alarms from its latest values.

    1. Lock the device's alarms. 2. Skip a device that is deleted or not in service.
    3. Load the type's rules. 4. Read the latest values of their channels. 5. Per rule with a
    latest value: raise or touch if it matches, else clear it (``recovered``). 6. Clear open
    threshold alarms whose rule is no longer declared, and those of a rule with no latest value
    whose stored condition is not the declared one (the rule was retargeted, so the alarm
    stands for a condition nobody declares), as ``rule_removed``. A rule that was evaluated
    has already moved its alarm's condition on through the touch.
    """
    await lock_target(db, device.id)
    current = (
        await db.execute(
            select(Device.deleted_at, Device.in_service, Device.device_type_id).where(
                Device.id == device.id
            )
        )
    ).one_or_none()
    if current is None or current.deleted_at is not None or not current.in_service:
        return ThresholdOutcome()

    declared = (
        await db.execute(
            select(DeviceType.alarm_rules, DeviceType.channels).where(
                DeviceType.id == current.device_type_id
            )
        )
    ).one()
    specs = _rules_adapter.validate_python(declared.alarm_rules)
    rules = _usable_rules(specs, _channels_adapter.validate_python(declared.channels))

    latest: dict[str, LatestRow] = {}
    channel_keys = sorted({r.parsed.channel for r in rules})
    if channel_keys:
        rows = await db.scalars(
            select(LatestRow).where(
                LatestRow.device_id == device.id, LatestRow.channel_key.in_(channel_keys)
            )
        )
        latest = {row.channel_key: row for row in rows}

    raised = touched = 0
    recovered: list[str] = []
    skipped: dict[str, str] = {}  # rule key -> declared condition, for rules with no value
    for rule in rules:
        rule_key = THRESHOLD_PREFIX + rule.key
        row = latest.get(rule.parsed.channel)
        value = _value(rule, row)
        if row is None or value is None:
            skipped[rule_key] = rule.condition
            continue
        if not matches(rule.parsed, value):
            recovered.append(rule_key)
            continue
        last_value: dict[str, Any] = {
            "channel": rule.parsed.channel,
            "value": value,
            "ts": row.ts.isoformat(),
        }
        result = await raise_or_touch(
            db,
            tenant_id=device.tenant_id,
            device_id=device.id,
            rule_key=rule_key,
            kind="threshold",
            severity=rule.severity,
            condition=rule.condition,
            value=last_value,
            now=now,
        )
        if result == "raised":
            raised += 1
        else:
            touched += 1

    cleared = 0
    if recovered:
        cleared += await clear_open(
            db, device_id=device.id, rule_keys=recovered, reason="recovered", now=now
        )

    # Every declared rule counts as declared here, usable or not: removal is about the type.
    declared_keys = {THRESHOLD_PREFIX + spec.key for spec in specs}
    open_alarms = (
        await db.execute(
            select(Alarm.rule_key, Alarm.condition).where(
                Alarm.device_id == device.id,
                Alarm.kind == "threshold",
                Alarm.status != "cleared",
            )
        )
    ).all()
    removed = sorted(
        key
        for key, condition in open_alarms
        if key not in declared_keys or (key in skipped and condition != skipped[key])
    )
    if removed:
        cleared += await clear_open(
            db, device_id=device.id, rule_keys=removed, reason="rule_removed", now=now
        )

    return ThresholdOutcome(raised=raised, touched=touched, cleared=cleared, skipped=len(skipped))
