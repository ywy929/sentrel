"""The change history: one row per changed field, written in the change's own transaction."""

from typing import Any

import httpx

from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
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


async def _setup(
    slug: str = "acme",
) -> tuple[Tenant, Site, Zone, Device, dict[str, str], dict[str, str]]:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    device = await make_device(zone, await make_device_type(tenant), name="Probe 1")
    admin = await make_user(f"admin@{slug}.example", tenant=tenant, role="admin")
    viewer = await make_user(f"viewer@{slug}.example", tenant=tenant, role="viewer")
    return tenant, site, zone, device, auth_headers(admin, tenant), auth_headers(viewer, tenant)


async def _changes(
    client: httpx.AsyncClient, h: dict[str, str], **query: Any
) -> list[dict[str, Any]]:
    r = await client.get(f"{API}/changes", params=query, headers=h)
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


async def test_taking_a_device_out_of_service_records_the_change_and_its_note(
    client: httpx.AsyncClient,
) -> None:
    _, _, _, device, admin, viewer = await _setup()
    r = await client.patch(
        f"{API}/devices/{device.id}",
        json={"inService": False, "note": "Compressor swap"},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert r.json()["serviceNote"] == "Compressor swap"
    [row] = await _changes(client, viewer, deviceId=str(device.id))
    assert {k: row[k] for k in ("entity", "entityId", "field", "before", "after", "note")} == {
        "entity": "device",
        "entityId": str(device.id),
        "field": "inService",
        "before": True,
        "after": False,
        "note": "Compressor swap",
    }
    assert row["actor"]["kind"] == "user"
    assert row["at"].endswith("Z")


async def test_each_changed_field_is_its_own_row_and_an_unchanged_one_writes_none(
    client: httpx.AsyncClient,
) -> None:
    _, site, _, device, admin, viewer = await _setup()
    other = await make_zone(site, "Freezer 2")
    r = await client.patch(
        f"{API}/devices/{device.id}",
        json={"name": "Probe 1", "zoneId": str(other.id), "plan": {"x": 3, "y": 4}},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    rows = await _changes(client, viewer, deviceId=str(device.id))
    assert sorted(row["field"] for row in rows) == ["plan", "zoneId"]  # the name did not change
    plan = next(row for row in rows if row["field"] == "plan")
    assert (plan["before"], plan["after"]) == (None, {"x": 3.0, "y": 4.0})


async def test_the_latest_service_note_comes_back_on_reads(client: httpx.AsyncClient) -> None:
    _, _, zone, device, admin, viewer = await _setup()
    await client.patch(
        f"{API}/devices/{device.id}",
        json={"inService": False, "note": "Out for repair"},
        headers=admin,
    )
    await client.patch(
        f"{API}/devices/{device.id}", json={"inService": True, "note": "Back"}, headers=admin
    )
    one = await client.get(f"{API}/devices/{device.id}", headers=viewer)
    assert one.json()["serviceNote"] == "Back"
    listed = await client.get(f"{API}/devices", params={"zoneId": str(zone.id)}, headers=viewer)
    assert [d["serviceNote"] for d in listed.json()["items"]] == ["Back"]


async def test_a_device_never_taken_out_has_no_service_note(client: httpx.AsyncClient) -> None:
    _, _, _, device, _, viewer = await _setup()
    assert (await client.get(f"{API}/devices/{device.id}", headers=viewer)).json()[
        "serviceNote"
    ] is None


async def test_a_note_is_at_most_500_characters_and_needs_a_change(
    client: httpx.AsyncClient,
) -> None:
    _, _, _, device, admin, _ = await _setup()
    long = await client.patch(
        f"{API}/devices/{device.id}", json={"inService": False, "note": "x" * 501}, headers=admin
    )
    assert long.status_code == 422
    alone = await client.patch(
        f"{API}/devices/{device.id}", json={"note": "just a note"}, headers=admin
    )
    assert alone.status_code == 422


async def test_a_refused_patch_writes_no_change(client: httpx.AsyncClient) -> None:
    tenant, _, _, device, admin, viewer = await _setup()
    elsewhere = await make_zone(await make_site(tenant, slug="far", name="Far away"), "Dock 1")
    r = await client.patch(
        f"{API}/devices/{device.id}",
        json={"name": "Renamed", "zoneId": str(elsewhere.id)},
        headers=admin,
    )
    assert r.status_code >= 400
    assert await _changes(client, viewer, deviceId=str(device.id)) == []
    assert (await client.get(f"{API}/devices/{device.id}", headers=viewer)).json()[
        "name"
    ] == "Probe 1"


async def test_a_types_thresholds_are_recorded(client: httpx.AsyncClient) -> None:
    tenant, _, _, device, admin, viewer = await _setup()
    r = await client.patch(
        f"{API}/device-types/{device.device_type_id}",
        json={
            "reportingIntervalSeconds": 60,
            "staleAfterSeconds": 300,
            "note": "Probes report every minute",
        },
        headers=admin,
    )
    assert r.status_code == 200, r.text
    rows = await _changes(client, viewer, deviceTypeId=str(device.device_type_id))
    assert sorted((row["field"], row["before"], row["after"], row["note"]) for row in rows) == [
        ("reportingIntervalSeconds", None, 60, "Probes report every minute"),
        ("staleAfterSeconds", None, 300, "Probes report every minute"),
    ]
    assert all(row["entity"] == "device_type" for row in rows)


async def test_a_lock_change_is_mirrored_and_its_events_stay(client: httpx.AsyncClient) -> None:
    _, site, _, _, admin, viewer = await _setup()
    # A new site starts locked: unlocking it is the change.
    r = await client.put(f"{API}/sites/{site.id}/write-lock", json={"locked": False}, headers=admin)
    assert r.status_code == 200, r.text
    [row] = await _changes(client, viewer, siteId=str(site.id))
    assert (row["entity"], row["field"], row["before"], row["after"]) == (
        "site",
        "writeLocked",
        True,
        False,
    )
    events = await client.get(f"{API}/sites/{site.id}/write-lock-events", headers=viewer)
    assert len(events.json()["items"]) == 1


async def test_a_site_reads_its_devices_changes_and_its_own_newest_first(
    client: httpx.AsyncClient,
) -> None:
    tenant, site, zone, device, admin, viewer = await _setup()
    elsewhere_zone = await make_zone(await make_site(tenant, slug="far", name="Far away"), "Dock 1")
    stranger = await make_device(
        elsewhere_zone, await make_device_type(tenant, name="Other"), external_id="x", name="X"
    )
    await client.patch(f"{API}/devices/{device.id}", json={"name": "First"}, headers=admin)
    await client.put(f"{API}/sites/{site.id}/write-lock", json={"locked": False}, headers=admin)
    await client.patch(f"{API}/devices/{stranger.id}", json={"name": "Elsewhere"}, headers=admin)
    await client.patch(f"{API}/devices/{device.id}", json={"name": "Second"}, headers=admin)
    rows = await _changes(client, viewer, siteId=str(site.id))
    assert [(row["field"], row["after"]) for row in rows] == [
        ("name", "Second"),
        ("writeLocked", False),
        ("name", "First"),
    ]


async def test_pages_of_fifty(client: httpx.AsyncClient) -> None:
    _, _, _, device, admin, viewer = await _setup()
    for i in range(52):
        await client.patch(f"{API}/devices/{device.id}", json={"name": f"Name {i}"}, headers=admin)
    first = (
        await client.get(f"{API}/changes", params={"deviceId": str(device.id)}, headers=viewer)
    ).json()
    assert len(first["items"]) == 50
    assert first["items"][0]["after"] == "Name 51"
    second = (
        await client.get(
            f"{API}/changes",
            params={"deviceId": str(device.id), "cursor": first["nextCursor"]},
            headers=viewer,
        )
    ).json()
    assert [row["after"] for row in second["items"]] == ["Name 1", "Name 0"]
    assert second["nextCursor"] is None


async def test_a_filter_is_required(client: httpx.AsyncClient) -> None:
    _, _, _, _, _, viewer = await _setup()
    assert (await client.get(f"{API}/changes", headers=viewer)).status_code == 422


async def test_another_tenant_sees_none_of_it(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    _, _, _, device, admin, _ = await _setup()
    await client.patch(f"{API}/devices/{device.id}", json={"name": "Renamed"}, headers=admin)
    r = await client_b.get(f"{API}/changes", params={"deviceId": str(device.id)})
    assert r.status_code == 200
    assert r.json()["items"] == []
