"""Fake vendor cloud with a per-device sample endpoint, a time filter and rate limiting.

It lists door events (``door_open`` / ``door_closed``) derived from the same seeded readings.
It also takes commands: ``setpoint`` (``args.value``) and ``defrost``. A ``setpoint`` makes
the device report the new value from the command's 60 s slot on.
"""

import math
import secrets
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from sentrel.fakevendors.data import (
    HISTORY_SECONDS,
    SLOT_SECONDS,
    FakeConfig,
    FakeDevice,
    Overrides,
    door_events,
    is_malformed,
    readings_at,
    slot_of,
)

NAMES: dict[str, dict[str, str]] = {
    "room": {"temperature": "temp", "humidity": "hum", "door_open": "door"},
    "fridge": {
        "setpoint": "sp",
        "evaporator": "evap",
        "compressor_running": "comp",
        "defrost": "dfr",
    },
}


class CommandBody(BaseModel):
    op: str
    args: dict[str, Any] = {}


def create_app(
    config: FakeConfig,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    app = FastAPI(title="chillnet (fake)")
    devices = {d.vendor_id: d for d in config.devices}
    recent: deque[float] = deque()
    overrides = Overrides()

    def authorize(x_api_key: Annotated[str | None, Header()] = None) -> None:
        if x_api_key is None or not secrets.compare_digest(x_api_key, config.secret):
            raise HTTPException(status_code=403, detail="forbidden")

    def sample(device: FakeDevice, slot: int) -> dict[str, Any]:
        t = datetime.fromtimestamp(slot * SLOT_SECONDS, UTC)
        names = NAMES[device.kind]
        readings = overrides.apply(device.vendor_id, slot, readings_at(device, t, seed=config.seed))
        v: dict[str, Any] = {names[k]: val for k, val in readings.items()}
        v["rssi"] = -60  # a metric sentrel does not model
        row: dict[str, Any] = {"v": v}
        if not is_malformed(config, slot):
            row["t"] = slot * SLOT_SECONDS
        return row

    def rate_limited() -> JSONResponse | None:
        """The 429 to answer when this second's budget (reads and commands) is spent."""
        if config.rate_limit_per_s is not None:
            now_m = monotonic()
            while recent and now_m - recent[0] >= 1:
                recent.popleft()
            if len(recent) >= config.rate_limit_per_s:
                return JSONResponse({"detail": "slow down"}, 429, headers={"Retry-After": "1"})
            recent.append(now_m)
        return None

    @app.get(
        "/api/devices/{device_id}/samples", dependencies=[Depends(authorize)], response_model=None
    )
    def samples(device_id: str, from_: Annotated[float, Query(alias="from")]) -> Any:
        if (limited := rate_limited()) is not None:
            return limited
        device = devices.get(device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="unknown device")
        now = clock().timestamp()
        start = math.ceil(max(from_, now - HISTORY_SECONDS) / SLOT_SECONDS)
        end = math.floor(now / SLOT_SECONDS)
        return {
            "deviceId": device_id,
            "samples": [sample(device, slot) for slot in range(start, end + 1)],
        }

    @app.get(
        "/api/devices/{device_id}/events", dependencies=[Depends(authorize)], response_model=None
    )
    def events(device_id: str, from_: Annotated[float, Query(alias="from")]) -> Any:
        if (limited := rate_limited()) is not None:
            return limited
        device = devices.get(device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="unknown device")
        now = clock().timestamp()
        start = math.ceil(max(from_, now - HISTORY_SECONDS) / SLOT_SECONDS)
        end = math.floor(now / SLOT_SECONDS)
        return {
            "deviceId": device_id,
            "events": door_events(device, start, end, seed=config.seed),
        }

    @app.post(
        "/api/devices/{device_id}/commands",
        dependencies=[Depends(authorize)],
        status_code=202,
        response_model=None,
    )
    def command(device_id: str, body: CommandBody) -> Any:
        if (limited := rate_limited()) is not None:
            return limited
        if device_id not in devices:
            raise HTTPException(status_code=404, detail="unknown device")
        if body.op == "setpoint":
            value = body.args.get("value")
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise HTTPException(status_code=400, detail="setpoint needs a numeric value")
            overrides.record(device_id, slot_of(clock()), "setpoint", value)
        elif body.op != "defrost":
            raise HTTPException(status_code=400, detail="unknown op")
        return {"ref": str(uuid.uuid4())}

    return app
