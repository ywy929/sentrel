"""``latest_crossed``: the latest step boundary at or before now, in a site's time zone."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sentrel.control.boundaries import latest_crossed

UTC_ZONE = ZoneInfo("UTC")
LONDON = ZoneInfo("Europe/London")


def test_latest_crossed_same_day() -> None:
    steps = [time(6, 0), time(12, 0), time(22, 0)]
    now = datetime(2026, 11, 21, 13, 5, tzinfo=UTC)
    assert latest_crossed(steps, UTC_ZONE, now) == (datetime(2026, 11, 21, 12, 0, tzinfo=UTC), 1)
    # A boundary exactly at now has been crossed.
    at = datetime(2026, 11, 21, 22, 0, tzinfo=UTC)
    assert latest_crossed(steps, UTC_ZONE, at) == (at, 2)


def test_latest_crossed_wraps_past_midnight() -> None:
    steps = [time(6, 0), time(22, 0)]
    now = datetime(2026, 11, 21, 2, 0, tzinfo=UTC)
    assert latest_crossed(steps, UTC_ZONE, now) == (datetime(2026, 11, 20, 22, 0, tzinfo=UTC), 1)


def test_latest_crossed_single_step() -> None:
    steps = [time(8, 0)]
    before = datetime(2026, 11, 21, 7, 59, tzinfo=UTC)
    after = datetime(2026, 11, 21, 8, 1, tzinfo=UTC)
    assert latest_crossed(steps, UTC_ZONE, before) == (datetime(2026, 11, 20, 8, 0, tzinfo=UTC), 0)
    assert latest_crossed(steps, UTC_ZONE, after) == (datetime(2026, 11, 21, 8, 0, tzinfo=UTC), 0)


def _boundaries(steps: list[time], tz: ZoneInfo, start: datetime, end: datetime) -> set[datetime]:
    """Every distinct boundary seen by a tick each minute from ``start`` to ``end``."""
    seen = set()
    now = start
    while now <= end:
        seen.add(latest_crossed(steps, tz, now)[0])
        now += timedelta(minutes=1)
    return seen


def test_dst_spring_gap_and_fall_overlap() -> None:
    """Europe/London, step at 01:30, checked with zoneinfo:

    - 2026-03-29, spring forward at 01:00 GMT to 02:00 BST: 01:30 does not exist. With
      ``fold=0`` it is read at the GMT offset, 01:30 UTC, which is 02:30 BST: the matching
      instant after the gap. The day before fires at 01:30 UTC (GMT), the day after at 00:30
      UTC (01:30 BST).
    - 2026-10-25, fall back at 02:00 BST to 01:00 GMT: 01:30 happens twice. ``fold=0`` is the
      first, BST: 00:30 UTC. The second, 01:30 UTC, fires nothing. The day before fires at
      00:30 UTC (BST), the day after at 01:30 UTC (GMT).
    """
    steps = [time(1, 30)]
    spring = _boundaries(
        steps,
        LONDON,
        datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
        datetime(2026, 3, 30, 12, 0, tzinfo=UTC),
    )
    assert spring == {
        datetime(2026, 3, 28, 1, 30, tzinfo=UTC),  # the day before, already crossed at start
        datetime(2026, 3, 29, 1, 30, tzinfo=UTC),  # 02:30 BST, once
        datetime(2026, 3, 30, 0, 30, tzinfo=UTC),  # 01:30 BST
    }
    assert latest_crossed(steps, LONDON, datetime(2026, 3, 29, 1, 29, tzinfo=UTC))[0] == datetime(
        2026, 3, 28, 1, 30, tzinfo=UTC
    )
    fall = _boundaries(
        steps,
        LONDON,
        datetime(2026, 10, 24, 12, 0, tzinfo=UTC),
        datetime(2026, 10, 26, 12, 0, tzinfo=UTC),
    )
    assert fall == {
        datetime(2026, 10, 24, 0, 30, tzinfo=UTC),  # the day before, already crossed at start
        datetime(2026, 10, 25, 0, 30, tzinfo=UTC),  # the first 01:30 (BST), once
        datetime(2026, 10, 26, 1, 30, tzinfo=UTC),  # 01:30 GMT
    }
    # The repeated 01:30 GMT on the change day still reports the first occurrence.
    assert latest_crossed(steps, LONDON, datetime(2026, 10, 25, 1, 45, tzinfo=UTC)) == (
        datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
        0,
    )


def test_non_utc_zone() -> None:
    steps = [time(6, 0), time(22, 0)]
    # Kuala Lumpur is UTC+8: 06:00 local is 22:00 UTC the day before.
    kl = ZoneInfo("Asia/Kuala_Lumpur")
    now = datetime(2026, 11, 21, 0, 0, tzinfo=UTC)  # 08:00 local on the 21st
    assert latest_crossed(steps, kl, now) == (datetime(2026, 11, 20, 22, 0, tzinfo=UTC), 0)
    now = datetime(2026, 11, 20, 21, 0, tzinfo=UTC)  # 05:00 local on the 21st
    assert latest_crossed(steps, kl, now) == (datetime(2026, 11, 20, 14, 0, tzinfo=UTC), 1)
    # New York in November is UTC-5: 22:00 local is 03:00 UTC the next day.
    ny = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 21, 4, 0, tzinfo=UTC)  # 23:00 local on the 20th
    assert latest_crossed(steps, ny, now) == (datetime(2026, 11, 21, 3, 0, tzinfo=UTC), 1)
    now = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)  # 07:00 local on the 21st
    assert latest_crossed(steps, ny, now) == (datetime(2026, 11, 21, 11, 0, tzinfo=UTC), 0)
