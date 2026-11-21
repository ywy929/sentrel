"""Fake vendor cloud with a paginated, newest-first list and no time filter.

It publishes with a delay (``lag_seconds``) and, like many real paginated APIs, repeats the
last item of each page at the start of the next.
"""

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query

from sentrel.fakevendors.data import (
    HISTORY_SECONDS,
    SLOT_SECONDS,
    FakeConfig,
    FakeDevice,
    is_malformed,
    readings_at,
    slot_of,
)

MAX_LIMIT = 200

NAMES: dict[str, dict[str, str]] = {
    "room": {
        "temperature": "tempC",
        "humidity": "rh",
        "door_open": "doorAjar",
    },
    "fridge": {
        "setpoint": "targetC",
        "evaporator": "coilC",
        "compressor_running": "compOn",
        "defrost": "defrostOn",
    },
}


def _metrics(device: FakeDevice, t: datetime, seed: int) -> dict[str, Any]:
    names = NAMES[device.kind]
    out: dict[str, Any] = {names[k]: v for k, v in readings_at(device, t, seed=seed).items()}
    out["signalDbm"] = -60  # a metric sentrel does not model
    return out


def create_app(
    config: FakeConfig, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> FastAPI:
    app = FastAPI(title="polarbase (fake)")

    def authorize(authorization: Annotated[str | None, Header()] = None) -> None:
        expected = f"Bearer {config.secret}"
        if authorization is None or not secrets.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    def snapshot(now: datetime) -> list[dict[str, Any]]:
        newest = slot_of(now - timedelta(seconds=config.lag_seconds))
        oldest = slot_of(now - timedelta(seconds=HISTORY_SECONDS))
        rows: list[dict[str, Any]] = []
        for slot in range(newest, oldest - 1, -1):
            t = datetime.fromtimestamp(slot * SLOT_SECONDS, UTC)
            for device in config.devices:
                rows.append(
                    {
                        "unitRef": device.vendor_id,
                        "capturedAt": "not-a-time" if is_malformed(config, slot) else t.isoformat(),
                        "metrics": _metrics(device, t, config.seed),
                    }
                )
        return rows

    @app.get("/v2/units/readings", dependencies=[Depends(authorize)])
    def readings(
        page_token: str | None = None, limit: Annotated[int, Query(ge=1)] = MAX_LIMIT
    ) -> dict[str, Any]:
        limit = min(limit, MAX_LIMIT)
        if page_token is None:
            now, start = clock(), 0
        else:
            try:
                epoch, offset = page_token.split(":")
                now, start = datetime.fromtimestamp(float(epoch), UTC), int(offset)
            except ValueError:
                raise HTTPException(status_code=400, detail="bad page token") from None
        rows = snapshot(now)
        # Resume one item early: the last item of the previous page appears again. A page of
        # one item cannot repeat and still advance, so it resumes where the last one ended.
        begin = max(start - 1, 0) if limit > 1 else start
        page = rows[begin : begin + limit]
        end = begin + len(page)
        more = end < len(rows)
        return {"units": page, "nextPageToken": f"{now.timestamp()}:{end}" if more else None}

    return app
