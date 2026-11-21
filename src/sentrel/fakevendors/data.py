"""Deterministic fake readings and the JSON config shared by both fake vendor clouds."""

import math
import random
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

SLOT_SECONDS = 60
HISTORY_SECONDS = 2 * 3600


class FakeDevice(BaseModel):
    vendor_id: str
    kind: Literal["room", "fridge"]
    # A room's mean air temperature: a chilled room by default, so a demo with the seeded
    # ``air.temperature > 8`` rule stays quiet until something warms it.
    room_temp_c: float = 3.0


class FakeConfig(BaseModel):
    secret: str
    devices: list[FakeDevice]
    seed: int = 0
    lag_seconds: int = 0
    rate_limit_per_s: float | None = None
    malformed_every: int | None = None

    @classmethod
    def load(cls, path: Path) -> "FakeConfig":
        return cls.model_validate_json(path.read_text(encoding="utf-8"))


def slot_of(t: datetime) -> int:
    return math.floor(t.timestamp() / SLOT_SECONDS)


class Overrides:
    """Values set by commands: from its 60 s slot on, a device reports the new value."""

    def __init__(self) -> None:
        self._set: dict[str, list[tuple[int, str, float]]] = {}

    def record(self, vendor_id: str, slot: int, key: str, value: float) -> None:
        self._set.setdefault(vendor_id, []).append((slot, key, value))

    def apply(
        self, vendor_id: str, slot: int, readings: dict[str, float | bool]
    ) -> dict[str, float | bool]:
        """``readings`` with the latest override at or before ``slot`` of each key it has."""
        out = dict(readings)
        for at, key, value in self._set.get(vendor_id, []):
            if at <= slot and key in out:
                out[key] = value
        return out


def is_malformed(config: FakeConfig, slot: int) -> bool:
    return config.malformed_every is not None and slot % config.malformed_every == 0


def readings_at(device: FakeDevice, t: datetime, *, seed: int) -> dict[str, float | bool]:
    """One sample per 60 s slot: the same device, slot and seed always give the same values."""
    slot = slot_of(t)
    rng = random.Random(zlib.crc32(f"{seed}:{device.vendor_id}:{slot}".encode()))
    wave = math.sin(slot / 30)
    if device.kind == "room":
        return {
            "temperature": round(device.room_temp_c + 2 * wave + rng.uniform(-0.3, 0.3), 2),
            "humidity": round(50 + 8 * wave + rng.uniform(-1, 1), 1),
            "door_open": rng.random() < 0.1,
        }
    return {
        "setpoint": 4.0,
        "evaporator": round(-8 + 3 * wave + rng.uniform(-0.5, 0.5), 2),
        "compressor_running": rng.random() < 0.6,
        "defrost": rng.random() < 0.05,
    }


def door_events(
    device: FakeDevice, first_slot: int, last_slot: int, *, seed: int
) -> list[dict[str, Any]]:
    """Door transitions of a room in the slots ``first_slot..last_slot``, from the same seeded
    ``door_open`` readings: ``door_open`` where a slot is open after a closed one, ``door_closed``
    where it is closed after an open one, with the seconds it was open. A fridge has no door."""
    if device.kind != "room":
        return []

    def is_open(slot: int) -> bool:
        t = datetime.fromtimestamp(slot * SLOT_SECONDS, UTC)
        return bool(readings_at(device, t, seed=seed)["door_open"])

    out: list[dict[str, Any]] = []
    for slot in range(first_slot, last_slot + 1):
        now_open, was_open = is_open(slot), is_open(slot - 1)
        if now_open == was_open:
            continue
        if now_open:
            out.append({"type": "door_open", "t": slot * SLOT_SECONDS})
        else:
            start = slot - 1
            while is_open(start - 1):
                start -= 1
            out.append(
                {"type": "door_closed", "t": slot * SLOT_SECONDS, "durationS": (slot - start) * 60}
            )
    return out
