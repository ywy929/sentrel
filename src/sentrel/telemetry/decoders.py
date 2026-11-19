"""Payload decoders for the broker lane, looked up by the name a device type stores.

A decoder turns raw bytes into samples. It checks shape only: coercing values and dropping
the ones that do not fit a channel belong to the ingest service.
"""

import json
import struct
from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from pydantic import ValidationError

from sentrel.telemetry.ingest import Sample
from sentrel.telemetry.schemas import IngestBody, SampleIn


class DecodeError(ValueError):
    """The payload is not in the decoder's format. The message never echoes the payload."""


class Decoder(Protocol):
    def decode(self, payload: bytes, received_at: datetime) -> list[Sample]: ...


def _validation_detail(error: ValidationError) -> str:
    # Only pydantic's own message: its `input` and `loc` can carry payload content.
    first = error.errors(include_input=False, include_url=False, include_context=False)[0]
    return f"invalid payload: {str(first['msg'])[:150]}"


class Passthrough:
    """UTF-8 JSON: the REST body, or one sample whose ``ts`` defaults to the receive time."""

    def decode(self, payload: bytes, received_at: datetime) -> list[Sample]:
        try:
            doc = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise DecodeError("payload is not UTF-8 JSON") from None
        if not isinstance(doc, dict):
            raise DecodeError("payload must be a JSON object")
        try:
            if "samples" in doc:
                return [
                    Sample(ts=s.ts, readings=s.readings)
                    for s in IngestBody.model_validate(doc).samples
                ]
            if "readings" in doc:
                one = SampleIn.model_validate({"ts": received_at, **doc})
                return [Sample(ts=one.ts, readings=one.readings)]
        except ValidationError as error:
            raise DecodeError(_validation_detail(error)) from None
        raise DecodeError('payload needs "samples" or "readings"')


_COLDROOM_V1 = struct.Struct(">BBhH")
_FAULT = -0x8000


class ColdroomV1:
    """Six bytes, big-endian: version 0x01, flags (bit 0 door open), temperature in hundredths
    of a degree as int16 (0x8000 is a sensor fault), humidity in tenths of a percent."""

    def decode(self, payload: bytes, received_at: datetime) -> list[Sample]:
        if len(payload) != _COLDROOM_V1.size:
            raise DecodeError(f"coldroom_v1 payload must be {_COLDROOM_V1.size} bytes")
        version, flags, temperature, humidity = _COLDROOM_V1.unpack(payload)
        if version != 1:
            raise DecodeError(f"unsupported coldroom_v1 version {version}")
        readings: dict[str, object] = {"door.open": bool(flags & 1)}
        if temperature != _FAULT:
            readings["air.temperature"] = temperature / 100
        readings["air.humidity"] = humidity / 10
        return [Sample(ts=received_at, readings=readings)]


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
