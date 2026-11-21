"""The one ingest path every event lane uses: validate, derive ids, insert, count.

1. Validate every event: its type, its body (a JSON object of at most 16 KiB that Postgres
   can store) and, for a registered type, the body's shape. ``strict`` (REST) raises
   ``EventInvalid`` for the first failure, before anything is inserted. Otherwise an invalid
   event is dropped.
2. An event stamped more than an hour after ``now`` is dropped.
3. The id is derived from the content, so a redelivery, or the same instant written in another
   time zone, is the same event. An id seen twice in one batch counts once; the rest are ignored.
4. One insert, ``ON CONFLICT DO NOTHING``; what it did not insert was already stored: ignored.

``inserted + ignored + dropped`` is always the batch size.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid5

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.events.models import Event
from sentrel.events.registry import EventInvalid, validate_registered

# Fixed for good: every stored event id is derived from it. Changing it would make every
# redelivery of an old event look new.
EVENT_NAMESPACE = UUID("6f0c2b0e-4d1a-5b7e-9c3a-8e2f1d4a7b65")

FUTURE_SKEW = timedelta(hours=1)
MAX_BODY_BYTES = 16 * 1024
TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

Source = Literal["rest", "broker", "vendor"]


@dataclass(frozen=True)
class EventIn:
    type: str
    ts: datetime  # aware
    body: dict[str, Any]


@dataclass(frozen=True)
class EventCounts:
    inserted: int
    ignored: int
    dropped: int


def canonical_json(body: dict[str, Any]) -> str:
    """Sorted keys, no whitespace, no ASCII escaping. ``ValueError`` for NaN or infinity.

    Numbers keep their JSON spelling (``1`` and ``1.0`` differ), so every lane must pass the
    parsed JSON unchanged.
    """
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def event_id(device_id: UUID, type_: str, ts: datetime, body: dict[str, Any]) -> UUID:
    digest = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    ts_utc = ts.astimezone(UTC).isoformat()
    return uuid5(EVENT_NAMESPACE, f"{device_id}|{type_}|{ts_utc}|{digest}")


def _has_nul(value: object) -> bool:
    """Whether any string or key in the JSON value holds a NUL, which jsonb cannot store."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _check(event: EventIn, tenant_id: UUID, device_id: UUID) -> None:
    """Raise ``EventInvalid`` unless the event can be stored."""
    if not TYPE_PATTERN.fullmatch(event.type):
        raise EventInvalid("type", "Must match ^[a-z][a-z0-9_.-]{0,63}$")
    if event.ts.tzinfo is None:
        raise EventInvalid("ts", "Must include a time zone")
    try:
        event.ts.astimezone(UTC)
    except OverflowError:
        raise EventInvalid("ts", "The time is out of range") from None
    try:
        # Encoding fails on an unpaired surrogate; Postgres jsonb refuses NUL anywhere.
        encoded = canonical_json(event.body).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError):
        raise EventInvalid("body", "Must be JSON that can be stored") from None
    if len(encoded) > MAX_BODY_BYTES:
        raise EventInvalid("body", f"Must be at most {MAX_BODY_BYTES} bytes")
    if _has_nul(event.body):
        raise EventInvalid("body", "Must be JSON that can be stored")
    try:
        validate_registered(event.type, event.body, tenant_id=tenant_id, device_id=device_id)
    except EventInvalid as exc:
        raise EventInvalid(f"body.{exc.field}", exc.message) from None


class StrictEventInvalid(EventInvalid):
    """The first invalid event of a strict batch: ``index`` is its position."""

    def __init__(self, index: int, field: str, message: str) -> None:
        super().__init__(field, message)
        self.index = index


async def ingest_events(
    db: AsyncSession,
    tenant_id: UUID,
    device_id: UUID,
    site_id: UUID,
    events: Sequence[EventIn],
    *,
    source: Source,
    now: datetime,
    strict: bool,
) -> EventCounts:
    valid: list[EventIn] = []
    dropped = 0
    for index, event in enumerate(events):
        try:
            _check(event, tenant_id, device_id)
        except EventInvalid as exc:
            if strict:
                raise StrictEventInvalid(index, exc.field, exc.message) from None
            dropped += 1
            continue
        valid.append(event)

    rows: dict[UUID, dict[str, Any]] = {}
    repeats = 0
    for event in valid:
        if event.ts > now + FUTURE_SKEW:
            dropped += 1
            continue
        eid = event_id(device_id, event.type, event.ts, event.body)
        if eid in rows:
            repeats += 1
            continue
        rows[eid] = {
            "id": eid,
            "tenant_id": tenant_id,
            "device_id": device_id,
            "site_id": site_id,
            "type": event.type,
            "ts": event.ts,
            "body": event.body,
            "source": source,
            "received_at": now,
        }

    inserted = 0
    if rows:
        stmt = insert(Event).on_conflict_do_nothing().returning(Event.id)
        inserted = len((await db.execute(stmt, list(rows.values()))).all())
    return EventCounts(inserted=inserted, ignored=repeats + len(rows) - inserted, dropped=dropped)
