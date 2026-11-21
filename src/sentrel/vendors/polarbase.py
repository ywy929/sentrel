"""Adapter for the polarbase fake cloud: a paginated newest-first list with no time filter."""

from collections.abc import Sequence
from datetime import datetime

from sentrel.vendors.base import (
    Capabilities,
    Snapshot,
    VendorAdapter,
    VendorPermanentError,
    filter_snapshots,
    parse_ts,
    register,
)

METRICS = {
    "tempC": "air.temperature",
    "rh": "air.humidity",
    "doorAjar": "door.open",
    "targetC": "control.setpoint",
    "coilC": "evaporator.temperature",
    "compOn": "compressor.running",
    "defrostOn": "defrost.active",
}
PAGE_SIZE = 200
# 2 h of 60 s samples for 50 devices is 30 pages; past this the pull fails rather than loop.
MAX_PAGES = 100
BAD_SHAPE = "vendor sent an unexpected response shape"


def _row(item: object) -> Snapshot | None:
    if not isinstance(item, dict):
        raise VendorPermanentError(BAD_SHAPE)
    unit, metrics = item.get("unitRef"), item.get("metrics")
    if not isinstance(unit, str) or not isinstance(metrics, dict):
        return None
    ts = parse_ts(item.get("capturedAt"))
    if ts is None:
        return None
    readings: dict[str, object] = {
        METRICS[k]: v for k, v in metrics.items() if k in METRICS and isinstance(v, int | float)
    }
    return Snapshot(unit, ts, readings)


@register
class PolarbaseAdapter(VendorAdapter):
    slug = "polarbase"
    display_name = "Polarbase"
    channel_keys = tuple(METRICS.values())

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(filters_by_time=False, pull_margin_seconds=1800, page_size=PAGE_SIZE)

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        rows: list[Snapshot] = []
        token: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            params = {"limit": str(PAGE_SIZE)}
            if token is not None:
                params["page_token"] = token
            body = await self.http.request(
                "GET",
                f"{self.base_url}/v2/units/readings",
                headers={"Authorization": f"Bearer {self.secret}"},
                params=params,
            )
            if not isinstance(body, dict) or not isinstance(body.get("units"), list):
                raise VendorPermanentError(BAD_SHAPE)
            for item in body["units"]:
                row = _row(item)
                if row is not None:
                    rows.append(row)
            token = body.get("nextPageToken")
            if token is None:
                break
            if not isinstance(token, str) or token in seen:
                raise VendorPermanentError(BAD_SHAPE)
            seen.add(token)
        else:
            raise VendorPermanentError("vendor sent more pages than the adapter reads")
        caps = self.capabilities()
        return filter_snapshots(
            rows, set(vendor_device_ids), since, filters_by_time=caps.filters_by_time
        )
