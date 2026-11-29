"""The shapes the device reads and the change routes share."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sentrel.changes.models import ChannelFlag
from sentrel.schemas import CamelModel


class Actor(CamelModel):
    id: UUID
    kind: Literal["user", "service"]


class FlagOut(CamelModel):
    channel_key: str
    state: Literal["faulty", "uncalibrated"]
    note: str | None
    set_by: Actor
    set_at: datetime


def flag_out(flag: ChannelFlag) -> FlagOut:
    return FlagOut(
        channel_key=flag.channel_key,
        state=flag.state,
        note=flag.note,
        set_by=Actor(id=flag.set_by_id, kind=flag.set_by_kind),
        set_at=flag.set_at,
    )
