"""The route the forwarder posts every uplink MQTT message to, as a Pub/Sub push envelope.

Ack contract: ``200`` for every outcome the message itself decides (``stored``, ``dropped``,
``duplicate``), ``401`` only for a bad caller secret, ``5xx`` only for a transient failure (a
database error, ``503 telemetry_busy``). The forwarder retries a ``5xx`` and nothing else, so
a content problem must never surface as one, and a transient one must leave nothing behind:
the telemetry and the reception row of a message commit in one transaction or not at all.

The order of work is the contract:

1. Parse the envelope. Anything unusable is ``dropped malformed_envelope`` with no reception
   (there may be no gateway to file it under).
2. Resolve the gateway in ``system_session()``: live, ``broker`` transport, live site and
   tenant. Otherwise ``dropped unknown_gateway``, no reception.
3. Ensure the reception month's partition, then in one ``tenant_session``: a message
   already logged is a ``duplicate`` and nothing else happens.
4. to 7. Find the device under that gateway, check the size, decode, ingest the readings and
   the events (never rejecting an event, only dropping it), evaluate the device's threshold
   rules if a reading was stored, and log the reception (``dropped`` with
   a reason, or ``stored`` with counts).

The device and its tenant come from the attributes the forwarder copied from the topic,
never from the payload.
"""

import base64
import hashlib
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.thresholds import evaluate_device
from sentrel.broker.gateways import find_live_broker_gateway
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import EXTERNAL_ID_PATTERN, Device
from sentrel.events.ingest import ingest_events
from sentrel.hierarchy.models import Site, Zone
from sentrel.internal.auth import require_caller
from sentrel.schemas import CamelModel
from sentrel.telemetry.decoders import DECODERS, DecodeError
from sentrel.telemetry.ingest import FUTURE_SKEW, MAX_AGE, ingest_samples
from sentrel.telemetry.partitions import ensure_months, month_of
from sentrel.telemetry.receptions import Outcome, Reception, ReceptionRow, record_reception
from sentrel.telemetry.schemas import DroppedOut

logger = logging.getLogger("sentrel.broker")

MAX_PAYLOAD_BYTES = 65_536
MAX_DETAIL_LENGTH = 200

router = APIRouter(
    prefix="/internal/broker",
    include_in_schema=False,
    dependencies=[Depends(require_caller("forwarder"))],
)

PushResult = Literal["stored", "dropped", "duplicate"]
DropReason = Literal[
    "malformed_envelope", "unknown_gateway", "unknown_device", "payload_too_large", "decode_error"
]


class EventCountsOut(CamelModel):
    inserted: int = 0
    ignored: int = 0
    dropped: int = 0


class PushOut(CamelModel):
    result: PushResult
    reason: DropReason | None = None
    accepted: int = 0
    duplicates: int = 0
    dropped: list[DroppedOut] = Field(default_factory=list)
    events: EventCountsOut = Field(default_factory=EventCountsOut)


class _PubSubMessage(CamelModel):
    data: str = ""  # Pub/Sub leaves out the data of an empty message
    message_id: str = Field(min_length=1, max_length=128)
    publish_time: str | None = None
    attributes: dict[str, str]


class _PushEnvelope(CamelModel):
    message: _PubSubMessage
    subscription: str | None = None


@dataclass(frozen=True)
class _Message:
    gateway_id: UUID
    external_id: str
    received_at: datetime
    message_id: str
    payload: bytes
    rssi: int | None
    snr: float | None


class _Malformed(Exception):
    """The envelope is unusable. The message is a short cause, never request content."""


_EXTERNAL_ID = re.compile(EXTERNAL_ID_PATTERN)


def _payload(data: str) -> bytes:
    """Standard or URL-safe base64, padding optional."""
    standard = data.replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(standard + "=" * (-len(standard) % 4), validate=True)
    except ValueError:
        raise _Malformed("data is not base64") from None


def _received_at(value: str | None, now: datetime) -> datetime:
    if value is None:
        raise _Malformed("receivedAt missing")
    try:
        received_at = datetime.fromisoformat(value)
    except ValueError:
        raise _Malformed("receivedAt is not ISO 8601") from None
    if received_at.tzinfo is None:
        raise _Malformed("receivedAt has no time zone")
    # The ingest window: keeps reception partitions inside the retention window.
    if received_at > now + FUTURE_SKEW or received_at < now - MAX_AGE:
        raise _Malformed("receivedAt outside the accepted window")
    return received_at


def _rssi(value: str | None) -> int | None:
    try:
        rssi = int(value) if value is not None else None
    except ValueError:
        return None
    return rssi if rssi is not None and -32768 <= rssi <= 32767 else None


def _snr(value: str | None) -> float | None:
    try:
        snr = float(value) if value is not None else None
    except ValueError:
        return None
    return snr if snr is not None and math.isfinite(snr) else None


def _parse(body: bytes, now: datetime) -> _Message:
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        raise _Malformed("body is not JSON") from None
    try:
        envelope = _PushEnvelope.model_validate(doc)
    except ValidationError:
        raise _Malformed("body is not a push envelope") from None
    message = envelope.message
    attributes = message.attributes
    try:
        gateway_id = UUID(attributes["gatewayId"])
    except (KeyError, ValueError):
        raise _Malformed("gatewayId missing or not a UUID") from None
    external_id = attributes.get("externalId")
    if external_id is None or _EXTERNAL_ID.fullmatch(external_id) is None:
        raise _Malformed("externalId missing or invalid")
    return _Message(
        gateway_id=gateway_id,
        external_id=external_id,
        received_at=_received_at(attributes.get("receivedAt"), now),
        message_id=message.message_id,
        payload=_payload(message.data),
        rssi=_rssi(attributes.get("rssi")),
        snr=_snr(attributes.get("snr")),
    )


def _reception(
    message: _Message,
    device_id: UUID | None,
    outcome: Outcome,
    *,
    reason: DropReason | None = None,
    detail: str | None = None,
    accepted: int = 0,
    duplicates: int = 0,
    dropped_readings: Mapping[str, int] | None = None,
    events: EventCountsOut | None = None,
) -> Reception:
    return Reception(
        gateway_id=message.gateway_id,
        received_at=message.received_at,
        message_id=message.message_id,
        device_id=device_id,
        external_id=message.external_id,
        payload_sha256=hashlib.sha256(message.payload).digest(),
        payload_size=len(message.payload),
        rssi=message.rssi,
        snr=message.snr,
        outcome=outcome,
        reason=reason,
        detail=detail,
        accepted=accepted,
        duplicates=duplicates,
        dropped_readings=dropped_readings or {},
        events_inserted=events.inserted if events else 0,
        events_ignored=events.ignored if events else 0,
        events_dropped=events.dropped if events else 0,
    )


async def _already_received(db: AsyncSession, message: _Message) -> bool:
    found = await db.scalar(
        select(ReceptionRow.gateway_id).where(
            ReceptionRow.gateway_id == message.gateway_id,
            ReceptionRow.message_id == message.message_id,
            ReceptionRow.received_at == message.received_at,
        )
    )
    return found is not None


async def _find_device(db: AsyncSession, message: _Message) -> tuple[Device, str, UUID] | None:
    """The live device (in a live zone and site) with this external id under this gateway,
    its type's decoder and its site. The type row is share-locked, as ``ingest_samples`` does, so
    the decoder cannot change before the message is stored."""
    row = (
        await db.execute(
            select(Device, DeviceType.decoder, Site.id)
            .join(DeviceType, DeviceType.id == Device.device_type_id)
            .join(Zone, Zone.id == Device.zone_id)
            .join(Site, Site.id == Zone.site_id)
            .where(
                Device.gateway_id == message.gateway_id,
                Device.external_id == message.external_id,
                Device.deleted_at.is_(None),
                Zone.deleted_at.is_(None),
                Site.deleted_at.is_(None),
            )
            .with_for_update(read=True, of=DeviceType)
        )
    ).first()
    return (row[0], row[1], row[2]) if row is not None else None


async def _log(db: AsyncSession, tenant_id: UUID, reception: Reception, reply: PushOut) -> PushOut:
    """Record ``reception``; a concurrent delivery that logged it first makes this a duplicate."""
    if not await record_reception(db, tenant_id=tenant_id, reception=reception):
        return PushOut(result="duplicate")
    return reply


async def _drop(
    db: AsyncSession,
    tenant_id: UUID,
    message: _Message,
    device_id: UUID | None,
    reason: DropReason,
    detail: str | None = None,
) -> PushOut:
    reception = _reception(message, device_id, "dropped", reason=reason, detail=detail)
    return await _log(db, tenant_id, reception, PushOut(result="dropped", reason=reason))


async def _deliver(db: AsyncSession, tenant_id: UUID, message: _Message) -> PushOut:
    if await _already_received(db, message):
        return PushOut(result="duplicate")
    found = await _find_device(db, message)
    if found is None:
        return await _drop(db, tenant_id, message, None, "unknown_device")
    device, decoder_name, site_id = found
    if len(message.payload) > MAX_PAYLOAD_BYTES:
        return await _drop(db, tenant_id, message, device.id, "payload_too_large")
    decoder = DECODERS.get(decoder_name)
    if decoder is None:
        detail = "the device type names no known decoder"
        return await _drop(db, tenant_id, message, device.id, "decode_error", detail)
    try:
        decoded = decoder.decode(message.payload, message.received_at)
    except DecodeError as error:
        detail = str(error)[:MAX_DETAIL_LENGTH]
        return await _drop(db, tenant_id, message, device.id, "decode_error", detail)

    now = datetime.now(UTC)
    result = await ingest_samples(db, device=device, samples=decoded.samples, now=now)
    if result.accepted > 0:
        await evaluate_device(db, device=device, now=now)
    events = EventCountsOut(dropped=decoded.dropped_events)
    if decoded.events:
        counts = await ingest_events(
            db,
            tenant_id,
            device.id,
            site_id,
            decoded.events,
            source="broker",
            now=now,
            strict=False,
        )
        events = EventCountsOut(
            inserted=counts.inserted,
            ignored=counts.ignored,
            dropped=counts.dropped + decoded.dropped_events,
        )
    reception = _reception(
        message,
        device.id,
        "stored",
        accepted=result.accepted,
        duplicates=result.duplicates,
        dropped_readings=dict(Counter(d.reason for d in result.dropped)),
        events=events,
    )
    reply = PushOut(
        result="stored",
        accepted=result.accepted,
        duplicates=result.duplicates,
        dropped=[DroppedOut(ts=d.ts, key=d.key, reason=d.reason) for d in result.dropped],
        events=events,
    )
    return await _log(db, tenant_id, reception, reply)


@router.post("/push")
async def push(request: Request) -> PushOut:
    # The raw body, not a model parameter: an invalid envelope is a 200 drop, never a 422.
    try:
        message = _parse(await request.body(), datetime.now(UTC))
    except _Malformed as cause:
        logger.warning("push dropped: malformed envelope (%s)", cause)
        return PushOut(result="dropped", reason="malformed_envelope")

    async with system_session() as db:
        gateway = await find_live_broker_gateway(db, message.gateway_id)
    if gateway is None:
        logger.warning("push dropped: unknown gateway %s", message.gateway_id)
        return PushOut(result="dropped", reason="unknown_gateway")

    # Before the tenant transaction touches `receptions` at all (see partitions): a lock it
    # held on the parent would block the partition's creation. record_reception's own
    # ensure is then a cache hit.
    await ensure_months({month_of(message.received_at.astimezone(UTC).date())}, "receptions")
    async with tenant_session(gateway.tenant_id) as db:
        return await _deliver(db, gateway.tenant_id, message)
