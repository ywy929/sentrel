"""Plan coordinates: where a zone, gateway or device sits on its site's plan, in metres.

A console draws a warehouse from these: zones as rectangles, gateways and devices as points.
All are optional. Values run from 0 to 10 000 metres; a size or a side is never zero.
"""

from typing import Annotated, Any

from pydantic import Field

from sentrel.schemas import CamelModel

Metres = Annotated[float, Field(ge=0, le=10_000, allow_inf_nan=False)]
Side = Annotated[float, Field(gt=0, le=10_000, allow_inf_nan=False)]


class PlanSize(CamelModel):
    width: Side
    height: Side


class PlanRect(CamelModel):
    x: Metres
    y: Metres
    width: Side
    height: Side


class PlanPoint(CamelModel):
    x: Metres
    y: Metres


def stored(value: CamelModel | None) -> dict[str, Any] | None:
    """The JSONB a plan is kept as."""
    return None if value is None else value.model_dump()
