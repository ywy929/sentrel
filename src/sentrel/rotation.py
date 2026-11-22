"""Where a budgeted run starts in its ordered work list.

A run cut short by its time budget leaves the end of its list undone. Starting each run at a
different place, (the run's minute since the epoch) mod the list's length and wrapping round,
keeps slow items early in the list from shutting out the same later items every time.
"""

from collections.abc import Sequence
from datetime import datetime


def rotated[T](items: Sequence[T], now: datetime) -> list[T]:
    """``items`` starting at offset (minute of ``now`` since the epoch) mod ``len(items)``."""
    if not items:
        return []
    start = int(now.timestamp() // 60) % len(items)
    return [*items[start:], *items[:start]]
