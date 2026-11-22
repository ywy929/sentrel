"""Where a budgeted run starts in its ordered work list.

A run cut short by its time budget leaves the end of its list undone. Starting each run at a
different place keeps slow items early in the list from shutting out the same later items
every time. The place is the number of whole cadences (the job's interval, in minutes) since
the epoch, mod the list's length, wrapping round: counting minutes instead would land a job
that runs every 5 minutes on the same start every run whenever the length is a multiple of 5.
"""

from collections.abc import Sequence
from datetime import datetime


def rotated[T](items: Sequence[T], now: datetime, cadence_minutes: int = 1) -> list[T]:
    """``items`` starting at offset (minutes since the epoch // ``cadence_minutes``) mod
    ``len(items)``."""
    if not items:
        return []
    start = int(now.timestamp() // 60) // cadence_minutes % len(items)
    return [*items[start:], *items[:start]]
