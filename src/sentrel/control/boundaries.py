"""Step boundaries: the instant a profile's step last came due, in a site's time zone.

A step time is a local time of day. Each candidate is built with ``datetime.combine(d, t,
tzinfo=tz)``, which uses ``fold=0``: a time in a spring-forward gap is read at the offset
before the gap, so it lands at the matching instant after it (01:30 in a 01:00 to 02:00 gap
is 02:30 new time); a time repeated by a fall-back is its first occurrence, so it fires once.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def latest_crossed(step_times: Sequence[time], tz: ZoneInfo, now: datetime) -> tuple[datetime, int]:
    """The latest step instant at or before ``now``, in UTC, and that step's index.

    Every step is tried on yesterday's and today's local dates. ``step_times`` is not empty,
    so yesterday's last step is always a candidate at or before ``now``.
    """
    today = now.astimezone(tz).date()
    # Compared in UTC: aware datetimes sharing a tzinfo compare by wall time, ignoring fold.
    candidates = [
        (datetime.combine(d, t, tzinfo=tz).astimezone(UTC), i)
        for d in (today - timedelta(days=1), today)
        for i, t in enumerate(step_times)
    ]
    return max(c for c in candidates if c[0] <= now)
