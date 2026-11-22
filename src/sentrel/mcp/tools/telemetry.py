"""Telemetry tools: the latest readings of devices, and one device's reading history."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.clock import server_now
from sentrel.identity.principal import Principal
from sentrel.mcp.results import (
    ToolError,
    ToolResult,
    clip_block,
    clip_line,
    stamp,
)
from sentrel.mcp.tools import ToolOut, ToolSpec, describe
from sentrel.schemas import CamelModel
from sentrel.telemetry import reads
from sentrel.telemetry.reads import MAX_RANGE, ReadError
from sentrel.telemetry.values import Value

MAX_DEVICES = 50
MAX_KEYS = 5
MAX_KEY_LENGTH = 65  # the longest channel key the catalogue allows
WINDOW_DAYS = MAX_RANGE.days
SAMPLE_CAP = 500


class ReadingItem(CamelModel):
    key: str
    data_type: str
    unit: str | None
    value: Value | None
    ts: datetime | None
    age_seconds: int | None


class DeviceLatest(CamelModel):
    device_id: UUID
    readings: list[ReadingItem]


class LatestReadingsOut(ToolOut):
    devices: list[DeviceLatest]
    not_found: list[UUID]


class Sample(CamelModel):
    ts: datetime
    value: Value | None


class Series(CamelModel):
    key: str
    count: int
    truncated: bool
    min: float | None
    max: float | None
    samples: list[Sample]


class ReadingHistoryOut(ToolOut):
    device_id: UUID
    from_: datetime = Field(alias="from")
    to: datetime
    series: list[Series]
    truncated_keys: list[str]


def _shown(value: Value | None) -> Value | None:
    return clip_block(value) if isinstance(value, str) else value


def _text(value: Value | None) -> str:
    if value is None:
        return "none"
    return str(value).lower() if isinstance(value, bool) else clip_line(str(value))


async def latest_readings(
    db: AsyncSession,
    principal: Principal,
    device_ids: Annotated[
        list[UUID],
        Field(
            alias="deviceIds",
            min_length=1,
            max_length=MAX_DEVICES,
            description=(
                f"Between 1 and {MAX_DEVICES} device ids, from find_devices or site_overview."
            ),
        ),
    ],
) -> ToolResult:
    now = server_now()
    found = await reads.bulk_latest(db, device_ids)
    devices = [
        DeviceLatest(
            device_id=item.device_id,
            readings=[
                ReadingItem(
                    key=r.key,
                    data_type=r.data_type,
                    unit=None if r.unit is None else clip_block(r.unit),
                    value=_shown(r.value),
                    ts=r.ts,
                    age_seconds=None if r.ts is None else max(0, int((now - r.ts).total_seconds())),
                )
                for r in item.readings
            ],
        )
        for item in found.items
    ]
    lines = [f"Latest readings as of {stamp(now)}."]
    for device in devices:
        lines.append(f"Device {device.device_id}:")
        for r in device.readings:
            unit = "" if r.unit is None else f" {clip_line(r.unit)}"
            when = "no reading yet" if r.ts is None else f"at {stamp(r.ts)}, {r.age_seconds}s ago"
            lines.append(f"- {r.key} = {_text(r.value)}{unit} ({when})")
    if found.missing:
        lines.append(
            "Not found: " + ", ".join(str(m) for m in found.missing) + "; call find_devices "
            "for valid ids."
        )
    data = LatestReadingsOut(server_now=now, devices=devices, not_found=found.missing)
    return ToolResult(text="\n".join(lines), data=data)


def _bound(name: str, raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise ToolError(
            f"The {name} argument is not a time in ISO 8601 form; send it like "
            f"2026-11-22T08:00:00Z and call reading_history again."
        ) from None
    if value.tzinfo is None:
        raise ToolError(
            f"The {name} argument has no UTC offset; add one, for example Z or +08:00, "
            "and call reading_history again."
        )
    return value


def _refusal(error: ReadError, key: str) -> ToolError:
    if error.code == "channel_not_found":
        return ToolError(
            f"This device has no channel {clip_line(key, 60)}; call get_device to see its "
            "channel keys."
        )
    if error.not_found:
        return ToolError("No device with that id; call find_devices to get one.")
    return ToolError(f"{error.message}; fix the window and call reading_history again.")


async def reading_history(
    db: AsyncSession,
    principal: Principal,
    device_id: Annotated[
        UUID,
        Field(
            alias="deviceId",
            description="A device's id, from find_devices or site_overview.",
        ),
    ],
    keys: Annotated[
        list[Annotated[str, Field(max_length=MAX_KEY_LENGTH)]],
        Field(
            min_length=1,
            max_length=MAX_KEYS,
            description=(
                f"Between 1 and {MAX_KEYS} channel keys of that device, such as "
                "air.temperature; get_device lists them."
            ),
        ),
    ],
    from_: Annotated[
        str,
        Field(
            alias="from",
            description=(
                "Start of the window (inclusive), ISO 8601 with a UTC offset, such as "
                "2026-11-22T00:00:00Z. Choose it yourself."
            ),
        ),
    ],
    to: Annotated[
        str | None,
        Field(
            description=(
                "End of the window (exclusive), ISO 8601 with a UTC offset. Leave it out for "
                f"now. The window may not exceed {WINDOW_DAYS} days."
            ),
        ),
    ] = None,
) -> ToolResult:
    now = server_now()
    start = _bound("from", from_)
    end = None if to is None else _bound("to", to)
    end = now if end is None else end
    series: list[Series] = []
    for key in dict.fromkeys(keys):
        try:
            page = await reads.history(db, device_id, key, start, end, SAMPLE_CAP, None)
        except ReadError as error:
            raise _refusal(error, key) from None
        samples = [Sample(ts=p.ts, value=_shown(p.value)) for p in page.items]
        numbers = [
            float(p.value)
            for p in page.items
            if isinstance(p.value, int | float) and not isinstance(p.value, bool)
        ]
        series.append(
            Series(
                key=key,
                count=len(samples),
                truncated=page.next_cursor is not None,
                min=min(numbers, default=None),
                max=max(numbers, default=None),
                samples=samples,
            )
        )
    truncated = [s.key for s in series if s.truncated]
    data = ReadingHistoryOut(
        server_now=now,
        device_id=device_id,
        from_=start,
        to=end,
        series=series,
        truncated_keys=truncated,
    )
    lines = [
        f"History of device {device_id} from {stamp(start)} to {stamp(end)}, "
        f"as of {stamp(now)}. The samples are in the structured content; summary per key:"
    ]
    for s in series:
        line = f"- {s.key}: {s.count} samples"
        if s.samples:
            line += f", first {stamp(s.samples[0].ts)}, last {stamp(s.samples[-1].ts)}"
        if s.min is not None:
            line += f", min {s.min}, max {s.max}"
        lines.append(line)
    if truncated:
        lines.append(
            f"Cut at {SAMPLE_CAP} samples: {', '.join(truncated)}. "
            f"The samples shown are the OLDEST {SAMPLE_CAP}; shorten the window "
            "(an earlier to, or a later from) to see the rest."
        )
    return ToolResult(text="\n".join(lines), data=data)


TOOLS = (
    ToolSpec(
        name="latest_readings",
        title="Latest readings",
        scope="telemetry:read",
        description=describe(
            use="Use this to see the most recent value of every channel of one or more devices.",
            returns=(
                "It returns, per device, each channel's key, value, unit and time with its age "
                "in seconds, and lists ids that match no device as not found."
            ),
            cap=f"It takes at most {MAX_DEVICES} devices per call.",
            then="Use reading_history with a device's id and channel keys for a time series.",
        ),
        output=LatestReadingsOut,
        handler=latest_readings,
    ),
    ToolSpec(
        name="reading_history",
        title="Reading history",
        scope="telemetry:read",
        description=describe(
            use=(
                "Use this to see how one device's channels changed over a time window, such "
                "as the temperature over the last day."
            ),
            returns=(
                "It returns each key's samples, oldest first, with their count, minimum and "
                "maximum."
            ),
            cap=(
                f"It holds {SAMPLE_CAP} samples per key, at most {MAX_KEYS} keys, and a window "
                f"of at most {WINDOW_DAYS} days; keys cut "
                "at the cap are named, so shorten the window."
            ),
            then="Use get_device to find a device's channel keys.",
        ),
        output=ReadingHistoryOut,
        handler=reading_history,
    ),
)
