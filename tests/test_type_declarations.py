"""Presentation declarations on device types: what a console needs to show a device's readings."""

from typing import Any

import httpx

from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_tenant, make_user

TYPES = "/api/v1/device-types"

CHANNELS: list[dict[str, Any]] = [
    {
        "key": "air.temperature",
        "dataType": "number",
        "unit": "°C",
        "label": "Air",
        "kind": "measurement",
    },
    {"key": "door.open", "dataType": "boolean", "kind": "state", "stateWords": ["shut", "open"]},
    {"key": "compressor.running", "dataType": "boolean", "isRunning": True},
    {"key": "power", "dataType": "number", "unit": "W", "quantity": "power", "additive": True},
    {
        "key": "energy.total",
        "dataType": "number",
        "unit": "kWh",
        "quantity": "energy",
        "runningTotal": True,
        "additive": True,
    },
    {
        "key": "energy.today",
        "dataType": "number",
        "unit": "kWh",
        "period": "day",
        "resets": "daily",
    },
    {"key": "doors.open", "dataType": "integer", "outOf": "doors.total"},
    {"key": "doors.total", "dataType": "integer"},
]


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


def _new(**overrides: Any) -> dict[str, Any]:
    return {"name": "Room controller", "channels": CHANNELS, **overrides}


async def test_kind_service_and_lead_read_back(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(
        TYPES,
        json=_new(
            kind="Room controller", service="Freezing", lead=["air.temperature", "door.open"]
        ),
        headers=h,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["kind"], body["service"], body["lead"]) == (
        "Room controller",
        "Freezing",
        ["air.temperature", "door.open"],
    )
    again = (await client.get(f"{TYPES}/{body['id']}", headers=h)).json()
    assert again["lead"] == ["air.temperature", "door.open"]


async def test_channel_declarations_round_trip(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    body = (await client.post(TYPES, json=_new(), headers=h)).json()
    by_key = {c["key"]: c for c in body["channels"]}
    assert by_key["air.temperature"]["label"] == "Air"
    assert by_key["door.open"]["stateWords"] == ["shut", "open"]
    assert by_key["compressor.running"]["isRunning"] is True
    assert by_key["energy.total"]["runningTotal"] is True
    assert by_key["energy.total"]["quantity"] == "energy"
    assert by_key["energy.today"] | {} == {
        "key": "energy.today",
        "dataType": "number",
        "unit": "kWh",
        "period": "day",
        "resets": "daily",
    }
    assert by_key["doors.open"]["outOf"] == "doors.total"


async def test_lead_names_only_declared_channels_at_most_three(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    unknown = await client.post(TYPES, json=_new(lead=["air.temperature", "nope"]), headers=h)
    assert unknown.status_code == 422
    assert "nope" in unknown.text
    four = await client.post(
        TYPES, json=_new(lead=["air.temperature", "door.open", "power", "energy.total"]), headers=h
    )
    assert four.status_code == 422
    repeated = await client.post(TYPES, json=_new(lead=["power", "power"]), headers=h)
    assert repeated.status_code == 422


async def test_state_words_only_on_booleans(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    bad = [{"key": "t", "dataType": "number", "stateWords": ["low", "high"]}]
    r = await client.post(TYPES, json=_new(channels=bad), headers=h)
    assert r.status_code == 422
    assert "stateWords" in r.text


async def test_numeric_declarations_only_on_numbers(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    for field, value in (
        ("period", "day"),
        ("resets", "daily"),
        ("additive", True),
        ("quantity", "power"),
    ):
        bad = [{"key": "b", "dataType": "boolean", field: value}]
        r = await client.post(TYPES, json=_new(channels=bad), headers=h)
        assert r.status_code == 422, field


async def test_out_of_names_another_numeric_channel(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    missing = [{"key": "a", "dataType": "integer", "outOf": "b"}]
    assert (await client.post(TYPES, json=_new(channels=missing), headers=h)).status_code == 422
    itself = [{"key": "a", "dataType": "integer", "outOf": "a"}]
    assert (await client.post(TYPES, json=_new(channels=itself), headers=h)).status_code == 422
    boolean = [
        {"key": "a", "dataType": "integer", "outOf": "b"},
        {"key": "b", "dataType": "boolean"},
    ]
    assert (await client.post(TYPES, json=_new(channels=boolean), headers=h)).status_code == 422


async def test_running_total_needs_a_quantity(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    bad = [{"key": "e", "dataType": "number", "runningTotal": True}]
    r = await client.post(TYPES, json=_new(channels=bad), headers=h)
    assert r.status_code == 422
    assert "runningTotal" in r.text


async def test_at_most_one_is_running(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    bad = [
        {"key": "a", "dataType": "boolean", "isRunning": True},
        {"key": "b", "dataType": "boolean", "isRunning": True},
    ]
    r = await client.post(TYPES, json=_new(channels=bad), headers=h)
    assert r.status_code == 422
    assert "isRunning" in r.text


async def test_dropping_a_lead_channel_is_refused(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    created = (await client.post(TYPES, json=_new(lead=["power"]), headers=h)).json()
    without_power = [c for c in CHANNELS if c["key"] != "power"]
    r = await client.patch(f"{TYPES}/{created['id']}", json={"channels": without_power}, headers=h)
    assert r.status_code == 422
    assert "lead" in r.text and "power" in r.text
    both = await client.patch(
        f"{TYPES}/{created['id']}",
        json={"channels": without_power, "lead": ["air.temperature"]},
        headers=h,
    )
    assert both.status_code == 200, both.text
    assert both.json()["lead"] == ["air.temperature"]


async def test_a_patch_sets_and_clears_kind_service_and_lead(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    created = (await client.post(TYPES, json=_new(), headers=h)).json()
    set_ = await client.patch(
        f"{TYPES}/{created['id']}",
        json={"kind": "Meter", "service": "Energy", "lead": ["power"]},
        headers=h,
    )
    assert (set_.json()["kind"], set_.json()["service"], set_.json()["lead"]) == (
        "Meter",
        "Energy",
        ["power"],
    )
    cleared = await client.patch(
        f"{TYPES}/{created['id']}", json={"kind": None, "service": None, "lead": []}, headers=h
    )
    assert (cleared.json()["kind"], cleared.json()["service"], cleared.json()["lead"]) == (
        None,
        None,
        [],
    )


async def test_a_type_with_no_declarations_reads_as_before(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    plain = [
        {"key": "air.temperature", "dataType": "number", "unit": "°C"},
        {"key": "door.open", "dataType": "boolean", "unit": None},
    ]
    body = (await client.post(TYPES, json={"name": "Plain", "channels": plain}, headers=h)).json()
    assert body["channels"] == plain
    assert (body["kind"], body["service"], body["lead"]) == (None, None, [])


async def test_a_viewer_can_read_declarations(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    admin = await _headers(acme)
    created = (await client.post(TYPES, json=_new(lead=["power"]), headers=admin)).json()
    viewer = await _headers(acme, "viewer")
    read = await client.get(f"{TYPES}/{created['id']}", headers=viewer)
    assert read.status_code == 200
    assert read.json()["lead"] == ["power"]
    refused = await client.patch(f"{TYPES}/{created['id']}", json={"lead": []}, headers=viewer)
    assert refused.status_code == 403
