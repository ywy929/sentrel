"""Sensor flags: a channel an operator marks faulty or uncalibrated, with a note."""

import httpx

from sentrel.devices.models import Device
from sentrel.hierarchy.models import Zone
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
CHANNELS: list[dict[str, object]] = [
    {"key": "temp.air", "dataType": "number", "unit": "°C"},
    {"key": "temp.coil", "dataType": "number", "unit": "°C"},
]


async def _setup(slug: str = "acme") -> tuple[Tenant, Zone, Device, dict[str, str], dict[str, str]]:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device = await make_device(
        zone, await make_device_type(tenant, channels=CHANNELS), name="Probe 1"
    )
    admin = await make_user(f"admin@{slug}.example", tenant=tenant, role="admin")
    viewer = await make_user(f"viewer@{slug}.example", tenant=tenant, role="viewer")
    return tenant, zone, device, auth_headers(admin, tenant), auth_headers(viewer, tenant)


def _flag_url(device: Device, key: str = "temp.air") -> str:
    return f"{API}/devices/{device.id}/flags/{key}"


async def test_a_flag_is_set_and_shows_on_the_device_and_the_list(
    client: httpx.AsyncClient,
) -> None:
    _, zone, device, admin, viewer = await _setup()
    r = await client.put(
        _flag_url(device), json={"state": "faulty", "note": "Reads -200"}, headers=admin
    )
    assert r.status_code == 200, r.text
    flag = r.json()
    assert (flag["channelKey"], flag["state"], flag["note"]) == ("temp.air", "faulty", "Reads -200")
    assert flag["setAt"].endswith("Z") and flag["setBy"]["kind"] == "user"
    one = (await client.get(f"{API}/devices/{device.id}", headers=viewer)).json()
    assert [(f["channelKey"], f["state"]) for f in one["flags"]] == [("temp.air", "faulty")]
    listed = (
        await client.get(f"{API}/devices", params={"zoneId": str(zone.id)}, headers=viewer)
    ).json()
    assert [[f["channelKey"] for f in d["flags"]] for d in listed["items"]] == [["temp.air"]]


async def test_editing_and_clearing_a_flag_are_both_recorded(client: httpx.AsyncClient) -> None:
    _, _, device, admin, viewer = await _setup()
    await client.put(_flag_url(device), json={"state": "faulty"}, headers=admin)
    edited = await client.put(
        _flag_url(device), json={"state": "uncalibrated", "note": "Drifts 2 °C"}, headers=admin
    )
    assert edited.json()["state"] == "uncalibrated"
    cleared = await client.delete(_flag_url(device), headers=admin)
    assert cleared.status_code == 204
    assert (await client.get(f"{API}/devices/{device.id}", headers=viewer)).json()["flags"] == []
    rows = (
        await client.get(f"{API}/changes", params={"deviceId": str(device.id)}, headers=viewer)
    ).json()["items"]
    assert [(r["entity"], r["field"], r["before"], r["after"]) for r in rows] == [
        ("channel_flag", "temp.air", "uncalibrated", None),
        ("channel_flag", "temp.air", "faulty", "uncalibrated"),
        ("channel_flag", "temp.air", None, "faulty"),
    ]


async def test_setting_the_same_flag_again_writes_no_change(client: httpx.AsyncClient) -> None:
    _, _, device, admin, viewer = await _setup()
    await client.put(_flag_url(device), json={"state": "faulty", "note": "a"}, headers=admin)
    await client.put(_flag_url(device), json={"state": "faulty", "note": "a"}, headers=admin)
    rows = (
        await client.get(f"{API}/changes", params={"deviceId": str(device.id)}, headers=viewer)
    ).json()["items"]
    assert len(rows) == 1


async def test_a_flag_needs_a_channel_the_device_has(client: httpx.AsyncClient) -> None:
    _, _, device, admin, _ = await _setup()
    assert (
        await client.put(_flag_url(device, "nope"), json={"state": "faulty"}, headers=admin)
    ).status_code == 404
    assert (
        await client.delete(_flag_url(device), headers=admin)
    ).status_code == 404  # nothing to clear


async def test_a_flag_outlives_its_channel_so_it_can_still_be_cleared(
    client: httpx.AsyncClient,
) -> None:
    _, _, device, admin, viewer = await _setup()
    await client.put(_flag_url(device, "temp.coil"), json={"state": "faulty"}, headers=admin)
    resync = await client.patch(
        f"{API}/device-types/{device.device_type_id}",
        json={"channels": CHANNELS[:1]},
        headers=admin,
    )
    assert resync.status_code == 200, resync.text
    one = (await client.get(f"{API}/devices/{device.id}", headers=viewer)).json()
    assert [c["key"] for c in one["channels"]] == ["temp.air"]
    assert [f["channelKey"] for f in one["flags"]] == ["temp.coil"]
    assert (await client.delete(_flag_url(device, "temp.coil"), headers=admin)).status_code == 204


async def test_the_state_and_the_note_are_checked(client: httpx.AsyncClient) -> None:
    _, _, device, admin, _ = await _setup()
    assert (
        await client.put(_flag_url(device), json={"state": "broken"}, headers=admin)
    ).status_code == 422
    assert (
        await client.put(
            _flag_url(device), json={"state": "faulty", "note": "x" * 501}, headers=admin
        )
    ).status_code == 422


async def test_a_viewer_may_not_flag(client: httpx.AsyncClient) -> None:
    _, _, device, _, viewer = await _setup()
    assert (
        await client.put(_flag_url(device), json={"state": "faulty"}, headers=viewer)
    ).status_code == 403
    assert (await client.delete(_flag_url(device), headers=viewer)).status_code == 403


async def test_another_tenants_device_is_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    _, _, device, _, _ = await _setup()
    assert (await client_b.put(_flag_url(device), json={"state": "faulty"})).status_code == 404
