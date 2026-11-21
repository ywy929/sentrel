"""Adapter for the chillnet fake cloud: one request per device, with a time filter."""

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
    "temp": "air.temperature",
    "hum": "air.humidity",
    "door": "door.open",
    "sp": "control.setpoint",
    "evap": "evaporator.temperature",
    "comp": "compressor.running",
    "dfr": "defrost.active",
}
BAD_SHAPE = "vendor sent an unexpected response shape"


@register
class ChillnetAdapter(VendorAdapter):
    slug = "chillnet"
    display_name = "Chillnet"
    channel_keys = tuple(METRICS.values())

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(filters_by_time=True, pull_margin_seconds=300)

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        rows: list[Snapshot] = []
        for device_id in vendor_device_ids:
            try:
                body = await self.http.request(
                    "GET",
                    f"{self.base_url}/api/devices/{device_id}/samples",
                    headers={"X-Api-Key": self.secret},
                    params={"from": str(int(since.timestamp()))},
                )
            except VendorPermanentError as exc:
                # An unknown device is skipped, not a failed pull. Auth errors still propagate.
                if "HTTP 404" in str(exc):
                    continue
                raise
            if not isinstance(body, dict) or not isinstance(body.get("samples"), list):
                raise VendorPermanentError(BAD_SHAPE)
            for item in body["samples"]:
                if not isinstance(item, dict) or not isinstance(item.get("v"), dict):
                    raise VendorPermanentError(BAD_SHAPE)
                ts = parse_ts(item.get("t"))
                if ts is None:
                    continue
                readings: dict[str, object] = {
                    METRICS[k]: v
                    for k, v in item["v"].items()
                    if k in METRICS and isinstance(v, int | float)
                }
                rows.append(Snapshot(device_id, ts, readings))
        caps = self.capabilities()
        return filter_snapshots(
            rows, set(vendor_device_ids), since, filters_by_time=caps.filters_by_time
        )
