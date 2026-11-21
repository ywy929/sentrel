"""Payload decoders for the broker lane, looked up by the name a device type stores.

A decoder turns raw bytes into samples and events. It checks shape only: coercing values and
dropping the ones that do not fit a channel, or an event that does not validate, belong to the
ingest services.
"""

import json
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pydantic import ValidationError

from sentrel.events.ingest import EventIn
from sentrel.telemetry.ingest import Sample
from sentrel.telemetry.schemas import IngestBody, SampleIn


class DecodeError(ValueError):
    """The payload is not in the decoder's format. The message never echoes the payload."""


@dataclass(frozen=True)
class Decoded:
    samples: list[Sample]
    events: list[EventIn] = field(default_factory=list)
    dropped_events: int = 0  # event entries of the wrong shape, left out of ``events``


class Decoder(Protocol):
    def decode(self, payload: bytes, received_at: datetime) -> Decoded: ...


def _event(entry: object) -> EventIn | None:
    """The event an entry describes, or ``None`` when it lacks a type, an aware ISO 8601 ``ts``
    or an object ``body``. The body is kept exactly as parsed."""
    if not isinstance(entry, dict):
        return None
    type_, ts, body = entry.get("type"), entry.get("ts"), entry.get("body")
    if not isinstance(type_, str) or not isinstance(ts, str) or not isinstance(body, dict):
        return None
    try:
        when = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return EventIn(type=type_, ts=when, body=body) if when.tzinfo is not None else None


def _validation_detail(error: ValidationError) -> str:
    # Only pydantic's own message: its `input` and `loc` can carry payload content.
    first = error.errors(include_input=False, include_url=False, include_context=False)[0]
    return f"invalid payload: {str(first['msg'])[:150]}"


class Passthrough:
    """UTF-8 JSON: the REST body, or one sample whose ``ts`` defaults to the receive time.

    Either may be joined by ``"events": [{type, ts, body}]``; a payload may carry readings,
    events or both. Readings are checked first: an invalid ``samples``/``readings`` part, or an
    ``events`` that is not a list, fails the whole payload (``DecodeError``), valid parts too.
    Only a malformed entry inside ``events`` is dropped on its own.
    """

    def decode(self, payload: bytes, received_at: datetime) -> Decoded:
        try:
            doc = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise DecodeError("payload is not UTF-8 JSON") from None
        if not isinstance(doc, dict):
            raise DecodeError("payload must be a JSON object")
        samples: list[Sample] = []
        events: list[EventIn] = []
        dropped = 0
        try:
            if "samples" in doc:
                samples = [
                    Sample(ts=s.ts, readings=s.readings)
                    for s in IngestBody.model_validate(doc).samples
                ]
            elif "readings" in doc:
                one = SampleIn.model_validate({"ts": received_at, **doc})
                samples = [Sample(ts=one.ts, readings=one.readings)]
        except ValidationError as error:
            raise DecodeError(_validation_detail(error)) from None
        if "events" in doc:
            entries = doc["events"]
            if not isinstance(entries, list):
                raise DecodeError('"events" must be a list')
            for entry in entries:
                event = _event(entry)
                if event is None:
                    dropped += 1
                else:
                    events.append(event)
        elif "samples" not in doc and "readings" not in doc:
            raise DecodeError('payload needs "samples", "readings" or "events"')
        return Decoded(samples, events, dropped)


_COLDROOM_V1 = struct.Struct(">BBhH")
_FAULT = -0x8000


class ColdroomV1:
    """Six bytes, big-endian: version 0x01, flags (bit 0 door open), temperature in hundredths
    of a degree as int16 (0x8000 is a sensor fault), humidity in tenths of a percent."""

    def decode(self, payload: bytes, received_at: datetime) -> Decoded:
        if len(payload) != _COLDROOM_V1.size:
            raise DecodeError(f"coldroom_v1 payload must be {_COLDROOM_V1.size} bytes")
        version, flags, temperature, humidity = _COLDROOM_V1.unpack(payload)
        if version != 1:
            raise DecodeError(f"unsupported coldroom_v1 version {version}")
        readings: dict[str, object] = {"door.open": bool(flags & 1)}
        if temperature != _FAULT:
            readings["air.temperature"] = temperature / 100
        readings["air.humidity"] = humidity / 10
        return Decoded([Sample(ts=received_at, readings=readings)])


def encode_coldroom_v1(*, temperature: float | None, humidity: float, door_open: bool) -> bytes:
    """Build a coldroom_v1 payload; ``temperature=None`` encodes the sensor-fault marker."""
    raw_temperature = _FAULT if temperature is None else round(temperature * 100)
    if raw_temperature == _FAULT and temperature is not None or raw_temperature > 0x7FFF:
        raise ValueError("temperature out of range")
    raw_humidity = round(humidity * 10)
    if not 0 <= raw_humidity <= 0xFFFF:
        raise ValueError("humidity out of range")
    return _COLDROOM_V1.pack(1, int(door_open), raw_temperature, raw_humidity)


DECODERS: Mapping[str, Decoder] = {"passthrough": Passthrough(), "coldroom_v1": ColdroomV1()}
