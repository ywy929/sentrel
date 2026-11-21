import math
from datetime import UTC, datetime, timedelta

import pytest

from sentrel.vendors import base
from sentrel.vendors.base import (
    Capabilities,
    Snapshot,
    VendorAdapter,
    VendorAuthError,
    VendorPermanentError,
    VendorTransientError,
    adapter_for,
    filter_snapshots,
    parse_ts,
    register,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _adapter(**attrs: object) -> type[VendorAdapter]:
    ns: dict[str, object] = {
        "channel_keys": (),
        "fetch": lambda self, ids, since: [],
        **attrs,
    }
    return type("A", (VendorAdapter,), ns)


def test_register_refuses_duplicates_and_missing_fields() -> None:
    reg: dict[str, type[VendorAdapter]] = {}
    good = _adapter(slug="alpha", display_name="Alpha")
    register(good, registry=reg)
    assert reg == {"alpha": good}
    with pytest.raises(ValueError):
        register(_adapter(slug="alpha", display_name="Again"), registry=reg)
    with pytest.raises(ValueError):
        register(_adapter(display_name="No slug"), registry=reg)
    with pytest.raises(ValueError):
        register(_adapter(slug="", display_name="Empty"), registry=reg)
    with pytest.raises(ValueError):
        register(_adapter(slug="beta"), registry=reg)
    assert list(reg) == ["alpha"]


def test_adapter_for_unknown_and_global_registry_untouched() -> None:
    before = dict(base.REGISTRY)
    with pytest.raises(KeyError):
        adapter_for("no-such-vendor")
    assert dict(base.REGISTRY) == before


def test_global_registry_is_read_only() -> None:
    with pytest.raises(TypeError):
        base.REGISTRY["intruder"] = base.VendorAdapter  # type: ignore[index]


def test_capabilities_defaults_and_error_classes() -> None:
    caps = Capabilities()
    assert (caps.filters_by_time, caps.pull_margin_seconds) == (False, 1800)
    assert caps.page_size is None
    assert caps.commands is False
    assert issubclass(VendorAuthError, VendorPermanentError)
    assert VendorTransientError(retry_after=3.0).retry_after == 3.0
    assert VendorTransientError().retry_after is None


def _snap(device: str, minutes: int) -> Snapshot:
    return Snapshot(device, T0 + timedelta(minutes=minutes), {"temperature.air": 1.0})


def test_filter_snapshots_drops_unknown_and_old() -> None:
    rows = [_snap("a", -10), _snap("a", 10), _snap("zzz", 10), _snap("b", 0)]
    out = filter_snapshots(rows, {"a", "b"}, T0, filters_by_time=False)
    assert [(s.vendor_device_id, s.ts) for s in out] == [
        ("a", T0 + timedelta(minutes=10)),
        ("b", T0),
    ]
    out = filter_snapshots(rows, {"a", "b"}, T0, filters_by_time=True)
    assert [s.vendor_device_id for s in out] == ["a", "a", "b"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-01T12:00:00+00:00", T0),
        ("2026-01-01T12:00:00Z", T0),
        ("2026-01-01T20:00:00+08:00", T0),
        ("2026-01-01T12:00:00", None),
        (1767268800, datetime(2026, 1, 1, 12, 0, tzinfo=UTC)),
        (1767268800.5, datetime(2026, 1, 1, 12, 0, 0, 500000, tzinfo=UTC)),
        ("abc", None),
        ("", None),
        (None, None),
        (True, None),
        (False, None),
        (math.nan, None),
        (math.inf, None),
        (1e30, None),
        (-1e30, None),
        ([1], None),
    ],
)
def test_parse_ts(value: object, expected: datetime | None) -> None:
    got = parse_ts(value)
    assert got == expected
    if got is not None:
        assert got.utcoffset() == timedelta(0)


async def test_base_adapter_refuses_commands() -> None:
    adapter = _adapter(slug="alpha", display_name="Alpha")(None, "http://x", "s")  # type: ignore[arg-type]
    with pytest.raises(VendorPermanentError) as info:
        await adapter.send_command("dev-1", "start_defrost", {})
    assert str(info.value) == "vendor does not accept commands"
    assert info.value.status is None
