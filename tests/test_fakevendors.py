import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from sentrel.cli import app as cli_app
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors import polarbase as fake_polarbase
from sentrel.fakevendors.data import FakeConfig, FakeDevice, readings_at, slot_of
from sentrel.vendors import polarbase as polarbase_adapter
from sentrel.vendors.base import (
    REGISTRY,
    VendorAuthError,
    VendorPermanentError,
    VendorTransientError,
)
from sentrel.vendors.chillnet import ChillnetAdapter
from sentrel.vendors.http import VendorHttp
from sentrel.vendors.polarbase import PolarbaseAdapter

NOW = datetime(2026, 11, 20, 12, 0, 30, tzinfo=UTC)
ROOM = FakeDevice(vendor_id="room-1", kind="room")
FRIDGE = FakeDevice(vendor_id="fridge-1", kind="fridge")
BASE = "http://vendor.test"
SECRET = "s3cret"


def _config(**extra: object) -> FakeConfig:
    return FakeConfig.model_validate({"secret": SECRET, "devices": [ROOM, FRIDGE], **extra})


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


def _polar(config: FakeConfig) -> FastAPI:
    return fake_polarbase.create_app(config, clock=lambda: NOW)


def _chill(config: FakeConfig, *, monotonic: Callable[[], float] = time.monotonic) -> FastAPI:
    return fake_chillnet.create_app(config, clock=lambda: NOW, monotonic=monotonic)


async def _no_sleep(_: float) -> None:
    return None


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {SECRET}"}


def test_readings_are_deterministic() -> None:
    t = datetime(2026, 11, 20, 12, 0, 5, tzinfo=UTC)
    same_slot = t + timedelta(seconds=40)
    assert readings_at(ROOM, t, seed=1) == readings_at(ROOM, same_slot, seed=1)
    assert readings_at(ROOM, t, seed=1) != readings_at(ROOM, t + timedelta(minutes=1), seed=1)
    assert set(readings_at(ROOM, t, seed=1)) == {"temperature", "humidity", "door_open"}
    assert set(readings_at(FRIDGE, t, seed=1)) == {
        "setpoint",
        "evaporator",
        "compressor_running",
        "defrost",
    }


async def test_polarbase_pages_and_repeats_boundary_item() -> None:
    async with _client(_polar(_config())) as c:
        first = (await c.get("/v2/units/readings", params={"limit": 5}, headers=_auth())).json()
        assert len(first["units"]) == 5
        assert first["nextPageToken"]
        second = (
            await c.get(
                "/v2/units/readings",
                params={"limit": 5, "page_token": first["nextPageToken"]},
                headers=_auth(),
            )
        ).json()
        assert second["units"][0] == first["units"][-1]
        stamps = [u["capturedAt"] for u in first["units"]]
        assert stamps == sorted(stamps, reverse=True)
        big = (await c.get("/v2/units/readings", params={"limit": 5000}, headers=_auth())).json()
        assert len(big["units"]) == 200


async def test_polarbase_pages_of_one_still_advance() -> None:
    async with _client(_polar(_config())) as c:
        seen, token = [], None
        for _ in range(4):
            params: dict[str, object] = {"limit": 1}
            if token is not None:
                params["page_token"] = token
            body = (await c.get("/v2/units/readings", params=params, headers=_auth())).json()
            seen.append(body["units"][0])
            token = body["nextPageToken"]
    assert len({json.dumps(u, sort_keys=True) for u in seen}) == 4


async def test_polarbase_hides_samples_inside_lag() -> None:
    async with _client(_polar(_config(lag_seconds=600))) as c:
        body = (await c.get("/v2/units/readings", params={"limit": 200}, headers=_auth())).json()
    newest = max(datetime.fromisoformat(u["capturedAt"]) for u in body["units"])
    assert newest == datetime(2026, 11, 20, 11, 50, tzinfo=UTC)  # the slot of NOW - 600 s


async def test_polarbase_bad_secret_401() -> None:
    async with _client(_polar(_config())) as c:
        resp = await c.get("/v2/units/readings", headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 401
        assert (await c.get("/v2/units/readings")).status_code == 401


async def test_polarbase_adapter_maps_and_filters_by_window() -> None:
    since = NOW - timedelta(minutes=10)
    async with _client(_polar(_config())) as c:
        adapter = PolarbaseAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        snaps = await adapter.fetch(["room-1", "fridge-1", "ghost"], since)
    assert {s.vendor_device_id for s in snaps} == {"room-1", "fridge-1"}
    assert all(s.ts >= since for s in snaps)
    room = [s for s in snaps if s.vendor_device_id == "room-1"]
    assert len({s.ts for s in room}) == 10  # 11:51 through 12:00
    assert set(room[0].readings) == {"air.temperature", "air.humidity", "door.open"}
    fridge = next(s for s in snaps if s.vendor_device_id == "fridge-1")
    assert set(fridge.readings) == {
        "control.setpoint",
        "evaporator.temperature",
        "compressor.running",
        "defrost.active",
    }


async def test_chillnet_from_filter_and_404() -> None:
    headers = {"X-Api-Key": SECRET}
    async with _client(_chill(_config())) as c:
        start = int((NOW - timedelta(minutes=5)).timestamp())
        body = (
            await c.get("/api/devices/room-1/samples", params={"from": start}, headers=headers)
        ).json()
        assert body["deviceId"] == "room-1"
        assert len(body["samples"]) == 5
        assert all(s["t"] >= start for s in body["samples"])
        old = (
            await c.get("/api/devices/room-1/samples", params={"from": 0}, headers=headers)
        ).json()
        assert len(old["samples"]) == 120  # capped at 2 h: 10:01 through 12:00
        missing = await c.get("/api/devices/ghost/samples", params={"from": start}, headers=headers)
        assert missing.status_code == 404
        wrong = await c.get(
            "/api/devices/room-1/samples", params={"from": start}, headers={"X-Api-Key": "x"}
        )
        assert wrong.status_code == 403


async def test_chillnet_rate_limit_429_then_adapter_retries() -> None:
    clock = [0.0]
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    app = _chill(_config(rate_limit_per_s=1), monotonic=lambda: clock[0])
    async with _client(app) as c:
        raw = {"X-Api-Key": SECRET}
        params = {"from": int(NOW.timestamp())}
        assert (
            await c.get("/api/devices/room-1/samples", params=params, headers=raw)
        ).status_code == 200
        limited = await c.get("/api/devices/room-1/samples", params=params, headers=raw)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "1"
        adapter = ChillnetAdapter(VendorHttp(c, sleep=sleep), BASE, SECRET)
        snaps = await adapter.fetch(["room-1"], NOW - timedelta(minutes=3))
    assert sleeps == [1.0]
    assert len(snaps) == 3


async def test_chillnet_adapter_skips_unknown_device() -> None:
    async with _client(_chill(_config())) as c:
        adapter = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        snaps = await adapter.fetch(["ghost", "room-1"], NOW - timedelta(minutes=3))
        assert {s.vendor_device_id for s in snaps} == {"room-1"}
        bad = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, "wrong")
        with pytest.raises(VendorAuthError):
            await bad.fetch(["room-1"], NOW - timedelta(minutes=3))


@pytest.mark.parametrize("vendor", ["polarbase", "chillnet"])
async def test_adapters_drop_rows_without_timestamp(vendor: str) -> None:
    config = _config(malformed_every=3)
    since = NOW - timedelta(minutes=30)
    if vendor == "polarbase":
        app = _polar(config)
        adapter_cls: type[PolarbaseAdapter] | type[ChillnetAdapter] = PolarbaseAdapter
    else:
        app = _chill(config)
        adapter_cls = ChillnetAdapter
    async with _client(app) as c:
        snaps = await adapter_cls(VendorHttp(c, sleep=_no_sleep), BASE, SECRET).fetch(
            ["room-1"], since
        )
    window = range(slot_of(since) + 1, slot_of(NOW) + 1)
    assert len(window) == 30
    expected = [slot for slot in window if slot % 3 != 0]
    assert len(expected) == 20
    assert sorted(slot_of(s.ts) for s in snaps) == expected


async def test_chillnet_adapter_fails_when_no_device_is_known() -> None:
    async with _client(_chill(_config())) as c:
        adapter = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        with pytest.raises(VendorPermanentError) as info:
            await adapter.fetch(["ghost", "phantom"], NOW - timedelta(minutes=3))
    assert info.value.status == 404


async def test_chillnet_adapter_escapes_the_device_id() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"samples": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        adapter = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        await adapter.fetch(["a/b?c"], NOW)
    assert paths[0].startswith("/api/devices/a%2Fb%3Fc/samples?")


async def test_chillnet_adapter_drops_a_sample_without_values() -> None:
    t = int(NOW.timestamp())
    body = {"samples": [{"t": t, "v": None}, {"t": t, "v": {"temp": 3.5}}]}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    ) as c:
        adapter = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        snaps = await adapter.fetch(["room-1"], NOW - timedelta(minutes=1))
    assert [s.readings for s in snaps] == [{"air.temperature": 3.5}]


async def test_polarbase_adapter_stops_after_the_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(polarbase_adapter, "MAX_PAGES", 3)
    pages = iter(range(100))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"units": [], "nextPageToken": f"p{next(pages)}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        adapter = PolarbaseAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        with pytest.raises(VendorPermanentError):
            await adapter.fetch(["room-1"], NOW)
    assert next(pages) == 3


async def test_adapters_reject_wrong_shapes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"null", headers={"content-type": "application/json"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    http = VendorHttp(client, sleep=_no_sleep)
    for adapter in (PolarbaseAdapter(http, BASE, SECRET), ChillnetAdapter(http, BASE, SECRET)):
        with pytest.raises(VendorPermanentError) as info:
            await adapter.fetch(["room-1"], NOW)
        assert "vendor.test" not in str(info.value)
    await client.aclose()


async def _setpoints(c: httpx.AsyncClient, device: str, since: datetime) -> list[float]:
    body = (
        await c.get(
            f"/api/devices/{device}/samples",
            params={"from": int(since.timestamp())},
            headers={"X-Api-Key": SECRET},
        )
    ).json()
    return [s["v"]["sp"] for s in body["samples"]]


async def test_chillnet_command_endpoint_and_setpoint_override() -> None:
    clock = [NOW]
    app = fake_chillnet.create_app(_config(), clock=lambda: clock[0])
    headers = {"X-Api-Key": SECRET}
    async with _client(app) as c:
        url = "/api/devices/fridge-1/commands"
        r = await c.post(url, json={"op": "setpoint", "args": {"value": -18}}, headers=headers)
        assert r.status_code == 202
        assert set(r.json()) == {"ref"}
        defrost = await c.post(url, json={"op": "defrost", "args": {}}, headers=headers)
        assert defrost.status_code == 202
        assert defrost.json()["ref"] != r.json()["ref"]
        clock[0] = NOW + timedelta(minutes=2)
        # 11:59 through 12:02: the command arrived at 12:00:30, in the 12:00 slot.
        assert await _setpoints(c, "fridge-1", NOW - timedelta(minutes=2)) == [4.0, -18, -18, -18]
        ghost = await c.post(
            "/api/devices/ghost/commands", json={"op": "defrost", "args": {}}, headers=headers
        )
        assert ghost.status_code == 404
        for bad in (
            {"op": "explode", "args": {}},
            {"op": "setpoint", "args": {}},
            {"op": "setpoint", "args": {"value": True}},
            {"op": "setpoint", "args": {"value": "cold"}},
        ):
            assert (await c.post(url, json=bad, headers=headers)).status_code == 400, bad
        wrong = await c.post(url, json={"op": "defrost", "args": {}}, headers={"X-Api-Key": "x"})
        assert wrong.status_code == 403


async def test_chillnet_commands_share_the_rate_limit() -> None:
    app = _chill(_config(rate_limit_per_s=1), monotonic=lambda: 0.0)
    headers = {"X-Api-Key": SECRET}
    async with _client(app) as c:
        ok = await c.get(
            "/api/devices/room-1/samples", params={"from": int(NOW.timestamp())}, headers=headers
        )
        assert ok.status_code == 200
        limited = await c.post(
            "/api/devices/fridge-1/commands",
            json={"op": "defrost", "args": {}},
            headers=headers,
        )
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "1"


async def test_chillnet_adapter_maps_commands() -> None:
    seen: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.raw_path.decode(), json.loads(request.content)))
        assert request.headers["X-Api-Key"] == SECRET
        return httpx.Response(202, json={"ref": "r-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        adapter = ChillnetAdapter(VendorHttp(c, sleep=_no_sleep), BASE, SECRET)
        assert await adapter.send_command("a/b", "set_setpoint", {"value": -18.0}) == "r-1"
        assert await adapter.send_command("fridge-1", "start_defrost", {}) == "r-1"
        with pytest.raises(VendorPermanentError) as info:
            await adapter.send_command("fridge-1", "reboot", {})
        assert str(info.value) == "command not supported by vendor"
    assert seen == [
        ("/api/devices/a%2Fb/commands", {"op": "setpoint", "args": {"value": -18.0}}),
        ("/api/devices/fridge-1/commands", {"op": "defrost", "args": {}}),
    ]


async def test_chillnet_adapter_command_errors_through_the_fake() -> None:
    async with _client(_chill(_config(rate_limit_per_s=1), monotonic=lambda: 0.0)) as c:
        http = VendorHttp(c, sleep=_no_sleep, max_retries=0)
        adapter = ChillnetAdapter(http, BASE, SECRET)
        assert await adapter.send_command("fridge-1", "start_defrost", {}) is not None
        with pytest.raises(VendorTransientError) as limited:
            await adapter.send_command("fridge-1", "start_defrost", {})
        assert limited.value.retry_after == 1.0
    async with _client(_chill(_config())) as c:
        http = VendorHttp(c, sleep=_no_sleep, max_retries=0)
        with pytest.raises(VendorPermanentError) as missing:
            await ChillnetAdapter(http, BASE, SECRET).send_command("ghost", "start_defrost", {})
        assert missing.value.status == 404
        with pytest.raises(VendorAuthError):
            await ChillnetAdapter(http, BASE, "wrong").send_command("fridge-1", "start_defrost", {})


def test_fake_vendor_names_are_invented() -> None:
    assert PolarbaseAdapter.slug == "polarbase"
    assert ChillnetAdapter.slug == "chillnet"
    assert REGISTRY["polarbase"] is PolarbaseAdapter
    assert REGISTRY["chillnet"] is ChillnetAdapter
    assert PolarbaseAdapter.capabilities().filters_by_time is False
    assert PolarbaseAdapter.capabilities().pull_margin_seconds == 1800
    assert PolarbaseAdapter.capabilities().page_size == 200
    assert ChillnetAdapter.capabilities().filters_by_time is True
    assert ChillnetAdapter.capabilities().pull_margin_seconds == 300
    assert ChillnetAdapter.capabilities().commands is True
    assert PolarbaseAdapter.capabilities().commands is False


def test_cli_fakevendor_serves_the_named_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: dict[str, object] = {}
    monkeypatch.setattr("sentrel.cli.uvicorn.run", lambda app, **kw: served.update(app=app, **kw))
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"secret": SECRET, "devices": [{"vendor_id": "a", "kind": "room"}]}))
    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["fakevendor", "chillnet", "--config", str(path), "--port", "9"]
    )
    assert result.exit_code == 0, result.output
    assert served["port"] == 9
    assert isinstance(served["app"], FastAPI)
    assert served["app"].title == "chillnet (fake)"
    bad = runner.invoke(cli_app, ["fakevendor", "nope", "--config", str(path), "--port", "9"])
    assert bad.exit_code == 1
    missing = runner.invoke(
        cli_app, ["fakevendor", "polarbase", "--config", str(tmp_path / "x"), "--port", "9"]
    )
    assert missing.exit_code == 1
