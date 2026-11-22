"""Acceptance: a room warms up, the alarm opens, and the assistant reports the right room and
duration, matching the site status table; and tenant B's assistant sees nothing of tenant A.

The simulator runs ``room-warming`` in-process against the session EMQX container, as in
``test_scenarios_e2e.py``. The model is scripted, but its answer is computed from the
``list_alarms`` structured content it was handed, so the room and duration it states come
through the real MCP session.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from starlette.types import ASGIApp

from sentrel import simulator
from sentrel.alarms.models import Alarm
from sentrel.assistant.eval import durations
from sentrel.assistant.model import (
    FakeModel,
    TextPiece,
    ToolCall,
    ToolCalls,
    TurnEvent,
    Usage,
    fake_factory,
)
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.scenarios import ScenarioBook
from sentrel.seed import DEVICE_TYPES
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from tests.conftest import auth_headers
from tests.emqx import Broker, stop_simulator
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)
from tests.mcp_helpers import running

pytestmark = pytest.mark.e2e

API = "/api/v1"
ASK = f"{API}/assistant/ask"
QUESTION = {"messages": [{"role": "user", "text": "Which room is too warm, and for how long?"}]}
POLL_TIMEOUT_S = 20
TEMP_HIGH = "threshold:temp_high"
RULES = [{"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"}]


class ReportsWarmRoom(FakeModel):
    """Calls ``list_alarms``, then answers from the structured content it was handed: the room
    and duration of the first ``temp_high`` alarm, or that no room is too warm."""

    def __init__(self) -> None:
        super().__init__([[ToolCalls([ToolCall("c1", "list_alarms", {})]), Usage(50, 5)]])

    async def turn(self) -> AsyncIterator[TurnEvent]:
        if not self.received:
            async for item in super().turn():
                yield item
            return
        [(call, outcome)] = self.received[-1]
        assert call.name == "list_alarms" and outcome.structured is not None, outcome.text
        warm = [a for a in outcome.structured["alarms"] if a["ruleKey"] == TEMP_HIGH]
        if not warm:
            yield TextPiece("No room is too warm right now.")
        else:
            room, seconds = warm[0]["target"]["zone"]["name"], warm[0]["openForSeconds"]
            yield TextPiece(
                f"{room} is too warm: its temp_high alarm has been open for "
                f"{seconds // 60} minutes and {seconds % 60} seconds."
            )
        yield Usage(80, 20)


@dataclass(frozen=True)
class WarmRoom:
    site: Site
    zone: Zone
    device: Device
    headers: dict[str, str]


async def _alarms(
    client: httpx.AsyncClient, device: Device, headers: dict[str, str]
) -> list[dict[str, Any]]:
    response = await client.get(
        f"{API}/alarms", params={"deviceId": str(device.id)}, headers=headers
    )
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _warm_a_room(broker: Broker, client: httpx.AsyncClient) -> WarmRoom:
    """Tenant A's "Chiller A" warms through the simulator and EMQX until ``temp_high`` opens;
    the simulator is stopped and its uplinks settled before this returns."""
    tenant = await make_tenant("acme")
    admin = auth_headers(await make_user("admin@acme.example", tenant=tenant, role="admin"), tenant)
    site = await make_site(tenant, "harbour", "Harbour Store")
    zone = await make_zone(site, "Chiller A")
    room_type = await make_device_type(
        tenant, channels=DEVICE_TYPES["Room sensor"], decoder="coldroom_v1"
    )
    async with system_session() as s:
        await s.execute(
            update(DeviceType).where(DeviceType.id == room_type.id).values(alarm_rules=RULES)
        )
    gateway = await make_gateway(site, kind="physical", hardware_id="gw-acme")
    device = await make_device(zone, room_type, "rs-1", gateway=gateway)
    minted = await client.post(f"{API}/gateways/{gateway.id}/broker-credentials", headers=admin)
    assert minted.status_code == 201, minted.text
    channels = [
        SimChannel(key=str(c["key"]), data_type=c["dataType"])  # type: ignore[arg-type]
        for c in DEVICE_TYPES["Room sensor"]
    ]
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=gateway.id,
                kind="physical",
                password=minted.json()["password"],
                devices=[
                    SimDevice(
                        external_id=device.external_id,
                        decoder="coldroom_v1",
                        channels=channels,
                        zone_id=device.zone_id,
                    )
                ],
            )
        ],
    )
    book = ScenarioBook(config)
    # Started ten minutes ago, so the room is already at its +8 C cap (see test_scenarios_e2e).
    book.start("room-warming", str(zone.id), 30, datetime.now(UTC) - timedelta(minutes=10))
    sim = asyncio.create_task(simulator.run(config, interval_s=0.5, seed=4, book=book))
    try:
        deadline = time.monotonic() + POLL_TIMEOUT_S
        while not any(a["ruleKey"] == TEMP_HIGH for a in await _alarms(client, device, admin)):
            assert time.monotonic() < deadline, "temp_high never opened"
            await asyncio.sleep(0.2)
    finally:
        await stop_simulator(sim)
    return WarmRoom(site, zone, device, admin)


async def _ask(live: ASGIApp, headers: dict[str, str]) -> list[dict[str, Any]]:
    """Ask through the route of an app whose lifespan runs (the in-process MCP session needs
    it)."""
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=live), base_url="http://test", headers=headers
        ) as client,
        client.stream("POST", ASK, json=QUESTION) as response,
    ):
        assert response.status_code == 200, await response.aread()
        return [
            json.loads(line[len("data: ") :])
            async for line in response.aiter_lines()
            if line.startswith("data: ")
        ]


def _inject(app: ASGIApp) -> ReportsWarmRoom:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    fake = ReportsWarmRoom()
    inner.state.model_factory = fake_factory(fake)
    return fake


def _answer(events: list[dict[str, Any]]) -> str:
    assert events[-1]["type"] == "done", events
    return "".join(e["delta"] for e in events if e["type"] == "text")


async def test_acceptance_room_warms_assistant_reports_room_and_duration(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    warm = await _warm_a_room(broker, client)
    fake = _inject(app)
    # Leaving the lifespan disposes the engines, so every read happens inside it.
    async with running(app) as live:
        events = await _ask(live, warm.headers)
        status = await client.get(f"{API}/sites/{warm.site.id}/status", headers=warm.headers)
    assert status.status_code == 200, status.text

    assert [e["type"] for e in events] == ["tool_start", "tool_end", "text", "done"]
    assert events[0]["name"] == "list_alarms"
    # The alarm the model was handed is the one the table shows.
    [(_, outcome)] = fake.received[0]
    assert outcome.structured is not None
    [handed] = [a for a in outcome.structured["alarms"] if a["ruleKey"] == TEMP_HIGH]
    [shown] = [a for a in status.json()["alarms"] if a["id"] == handed["id"]]
    assert shown["ruleKey"] == TEMP_HIGH and shown["zone"]["name"] == "Chiller A"

    answer = _answer(events)
    assert shown["zone"]["name"] in answer
    [stated] = durations(answer)
    assert abs(stated - shown["openForSeconds"]) <= 60, (answer, shown["openForSeconds"])


async def test_acceptance_tenant_b_assistant_sees_no_tenant_a_facts(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    warm = await _warm_a_room(broker, client)
    tenant_b = await make_tenant("borealis")
    b_site = await make_site(tenant_b, "north-yard", "North Yard")
    b_zone = await make_zone(b_site, "Freezer North")
    b_type = await make_device_type(tenant_b, channels=DEVICE_TYPES["Room sensor"])
    b_device = await make_device(b_zone, b_type, "b-rs-1")
    # Tenant B's own warm room, raised three minutes ago, so its list is not trivially empty.
    raised = datetime.now(UTC) - timedelta(minutes=3)
    b_alarm = Alarm(
        tenant_id=tenant_b.id,
        device_id=b_device.id,
        rule_key=TEMP_HIGH,
        kind="threshold",
        severity="major",
        status="active",
        raised_at=raised,
        last_evaluated_at=raised,
    )
    async with system_session() as s:
        s.add(b_alarm)
    b_viewer = await make_user("viewer@borealis.example", tenant=tenant_b, role="viewer")
    fake = _inject(app)
    async with running(app) as live:
        events = await _ask(live, auth_headers(b_viewer, tenant_b))
        still_open = await _alarms(client, warm.device, warm.headers)

    assert [e["type"] for e in events] == ["tool_start", "tool_end", "text", "done"]
    # B sees exactly its own alarm, and the answer is about its own room.
    [(_, outcome)] = fake.received[0]
    assert outcome.structured is not None
    assert [a["id"] for a in outcome.structured["alarms"]] == [str(b_alarm.id)]
    answer = _answer(events)
    assert answer.startswith("Freezer North is too warm")
    [stated] = durations(answer)
    assert abs(stated - 180) <= 60
    # Tenant A's alarm is still open, and nothing of it reached tenant B's stream.
    assert any(a["ruleKey"] == TEMP_HIGH for a in still_open)
    streamed = json.dumps(events)
    for fact in ("Chiller A", "Harbour Store", str(warm.zone.id), str(warm.device.id)):
        assert fact not in streamed
