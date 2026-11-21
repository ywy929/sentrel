"""Deterministic fake readings and the JSON config shared by both fake vendor clouds."""

import math
import random
import zlib
from datetime import datetime
from pathlib import Path
from typing import Literal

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
