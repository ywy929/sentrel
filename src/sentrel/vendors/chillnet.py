"""Adapter for the chillnet fake cloud: one request per device, with a time filter.

An unknown device (404) is skipped, but when every device asked for is unknown the base URL
is most likely wrong, so the pull fails as permanent rather than reporting "ok" with no data.
A sample that is not an object fails the pull; one without a timestamp or a ``v`` object is
dropped (the same rule as polarbase).

Commands go to ``POST /api/devices/{id}/commands`` as ``{"op", "args"}``; only the commands
in ``OPS`` are supported.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from urllib.parse import quote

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
# sentrel command name -> chillnet op. Parameters pass through as the op's args.
OPS = {"set_setpoint": "setpoint", "start_defrost": "defrost"}


@register
class ChillnetAdapter(VendorAdapter):
    slug = "chillnet"
    display_name = "Chillnet"
    channel_keys = tuple(METRICS.values())

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(filters_by_time=True, pull_margin_seconds=300, commands=True)

    async def send_command(
        self, vendor_device_id: str, name: str, params: Mapping[str, object]
    ) -> str | None:
        op = OPS.get(name)
        if op is None:
            raise VendorPermanentError("command not supported by vendor")
        body = await self.http.request(
            "POST",
            f"{self.base_url}/api/devices/{quote(vendor_device_id, safe='')}/commands",
            headers={"X-Api-Key": self.secret},
            json={"op": op, "args": dict(params)},
        )
        # Any 2xx means the vendor accepted the command; a reference is a bonus.
        ref = body.get("ref") if isinstance(body, dict) else None
        return ref if isinstance(ref, str) else None

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        rows: list[Snapshot] = []
        unknown = 0
        for device_id in vendor_device_ids:
            try:
                body = await self.http.request(
                    "GET",
                    f"{self.base_url}/api/devices/{quote(device_id, safe='')}/samples",
                    headers={"X-Api-Key": self.secret},
                    params={"from": str(int(since.timestamp()))},
                )
            except VendorPermanentError as exc:
                # An unknown device is skipped, not a failed pull. Auth errors still propagate.
                if exc.status == 404:
                    unknown += 1
                    continue
                raise
            if not isinstance(body, dict) or not isinstance(body.get("samples"), list):
                raise VendorPermanentError(BAD_SHAPE)
            for item in body["samples"]:
                if not isinstance(item, dict):
                    raise VendorPermanentError(BAD_SHAPE)
                ts = parse_ts(item.get("t"))
                if ts is None or not isinstance(item.get("v"), dict):
                    continue
                readings: dict[str, object] = {
                    METRICS[k]: v
                    for k, v in item["v"].items()
                    if k in METRICS and isinstance(v, int | float)
                }
                rows.append(Snapshot(device_id, ts, readings))
        if vendor_device_ids and unknown == len(vendor_device_ids):
            raise VendorPermanentError("vendor knows none of the devices (HTTP 404)", 404)
        caps = self.capabilities()
        return filter_snapshots(
            rows, set(vendor_device_ids), since, filters_by_time=caps.filters_by_time
        )
