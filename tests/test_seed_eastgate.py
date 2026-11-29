"""The Eastgate demo site: an opt-in, console-sized warehouse in the first demo tenant."""

import json
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import CliRunner

PASSWORD = "seed-password-for-tests"
EASTGATE_DEVICES = 270  # on Eastgate's own broker gateways
EASTGATE_VENDOR_DEVICES = {"pb-eastgate-1", "pb-eastgate-2", "pb-eastgate-3"}


async def _one(conn: AsyncConnection, sql: str, **params: object) -> int:
    return int((await conn.execute(text(sql), params)).scalar_one())


async def _site_id(conn: AsyncConnection) -> object:
    return (await conn.execute(text("select id from sites where slug = 'eastgate'"))).scalar_one()


async def test_the_default_seed_has_no_eastgate(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _one(owner_conn, "select count(*) from sites where slug = 'eastgate'") == 0


async def test_the_seed_creates_eastgate(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    result = await cli_runner.invoke(["seed", "--eastgate"])
    assert result.exit_code == 0, result.output
    site = await _site_id(owner_conn)
    tenant = (
        await owner_conn.execute(
            text("select t.slug from sites s join tenants t on t.id = s.tenant_id where s.id = :s"),
            {"s": site},
        )
    ).scalar_one()
    assert tenant == "northwind-cold"
    assert await _one(owner_conn, "select count(*) from zones where site_id = :s", s=site) == 12
    physical = "select count(*) from gateways where site_id = :s and kind = 'physical'"
    assert await _one(owner_conn, physical, s=site) == 3
    devices = (
        "select count(*) from devices d join zones z on z.id = d.zone_id "
        "where z.site_id = :s and d.deleted_at is null"
    )
    assert await _one(owner_conn, devices, s=site) == EASTGATE_DEVICES + len(
        EASTGATE_VENDOR_DEVICES
    )


async def test_eastgate_has_a_vendor_cloud_gateway_beside_quaysides(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Four gateways, one of them a vendor cloud that can be made to fail; the first site keeps
    # its own vendor gateway and devices on the same integration.
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    for _ in range(2):  # and a second run changes nothing
        assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    rows = (
        await owner_conn.execute(
            text(
                "select s.slug, g.plan is not null as placed, "
                "array_agg(d.external_id order by d.external_id) "
                "from gateways g join sites s on s.id = g.site_id "
                "join vendor_integrations i on i.id = g.integration_id "
                "join tenants t on t.id = g.tenant_id "
                "left join devices d on d.gateway_id = g.id and d.deleted_at is null "
                "where g.kind = 'vendor_cloud' and i.vendor = 'polarbase' "
                "and t.slug = 'northwind-cold' "
                "and g.deleted_at is null group by s.slug, g.plan"
            )
        )
    ).all()
    by_site = {slug: (placed, set(ids)) for slug, placed, ids in rows}
    assert by_site["eastgate"] == (True, EASTGATE_VENDOR_DEVICES)
    others = [ids for slug, (_, ids) in by_site.items() if slug != "eastgate"]
    assert others == [{"pb-fridge-1", "pb-room-1", "pb-room-2"}]
    site = await _site_id(owner_conn)
    assert (
        await _one(
            owner_conn,
            "select count(*) from gateways where site_id = :s and deleted_at is null "
            "and kind in ('physical', 'vendor_cloud')",
            s=site,
        )
        == 4
    )


def test_the_fake_vendor_cloud_serves_eastgates_devices_only_with_eastgate() -> None:
    from sentrel.seed import fakevendor_configs

    def served(eastgate: bool) -> set[str]:
        configs = fakevendor_configs({"polarbase": "s", "chillnet": "s"}, eastgate=eastgate)
        return {d.vendor_id for d in configs["polarbase"].devices}

    assert EASTGATE_VENDOR_DEVICES <= served(True)
    assert not EASTGATE_VENDOR_DEVICES & served(False)


async def test_a_second_seed_run_changes_nothing(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    before = await _one(owner_conn, "select count(*) from devices")
    second = await cli_runner.invoke(["seed", "--eastgate"])
    assert second.exit_code == 0, second.output
    assert await _one(owner_conn, "select count(*) from devices") == before
    assert await _one(owner_conn, "select count(*) from sites where slug = 'eastgate'") == 1


async def test_the_seeded_types_carry_declarations(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    rows = (
        await owner_conn.execute(
            text(
                "select dt.name, dt.kind, dt.service, dt.lead, dt.channels from device_types dt "
                "join tenants t on t.id = dt.tenant_id where t.slug = 'northwind-cold'"
            )
        )
    ).all()
    by_name = {r.name: r for r in rows}
    assert {"Door sensor", "Compressor meter", "Zone meter"} <= by_name.keys()
    for r in rows:
        assert r.kind and r.service, r.name
        assert 1 <= len(r.lead) <= 3, r.name
    meter = {c["key"]: c for c in by_name["Compressor meter"].channels}
    assert meter["energy.total"]["runningTotal"] is True
    assert meter["energy.total"]["quantity"] == "energy"
    assert meter["compressor.running"]["isRunning"] is True
    controller = {c["key"]: c for c in by_name["Refrigeration controller"].channels}
    assert controller["defrost.active"]["stateWords"] == ["off", "defrosting"]


async def test_zones_have_plan_rectangles_inside_the_site_plan(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    site = await _site_id(owner_conn)
    plan = (
        await owner_conn.execute(text("select plan from sites where id = :s"), {"s": site})
    ).scalar_one()
    assert plan == {"width": 120.0, "height": 80.0}
    for (rect,) in (
        await owner_conn.execute(text("select plan from zones where site_id = :s"), {"s": site})
    ).all():
        assert rect["x"] >= 0 and rect["y"] >= 0
        assert rect["x"] + rect["width"] <= plan["width"]
        assert rect["y"] + rect["height"] <= plan["height"]


async def test_some_devices_are_unlocated_and_some_out_of_service(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    site = await _site_id(owner_conn)
    scope = "from devices d join zones z on z.id = d.zone_id where z.site_id = :s"
    unlocated = await _one(owner_conn, f"select count(*) {scope} and d.plan is null", s=site)  # noqa: S608
    out = await _one(owner_conn, f"select count(*) {scope} and not d.in_service", s=site)  # noqa: S608
    assert 10 <= unlocated <= 40
    assert 2 <= out <= 10


async def test_the_simulator_config_covers_every_eastgate_device_on_the_broker(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    path = tmp_path / "simulator.json"
    assert (
        await cli_runner.invoke(["seed", "--eastgate", "--simulator-config", str(path)])
    ).exit_code == 0
    config = json.loads(path.read_text(encoding="utf-8"))
    simulated = {d["externalId"] for g in config["gateways"] for d in g["devices"]}
    eastgate = set(
        (
            await owner_conn.scalars(
                text(
                    "select d.external_id from devices d join gateways g on g.id = d.gateway_id "
                    "where d.external_id like 'eastgate-%' and g.transport = 'broker'"
                )
            )
        ).all()
    )
    assert len(eastgate) == EASTGATE_DEVICES
    assert eastgate <= simulated


async def test_eastgates_freezers_defrost_on_a_schedule(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The console compares a schedule's expected defrost with what the controller measures.
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    for _ in range(2):
        assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    rows = (
        await owner_conn.execute(
            text(
                "select z.name, p.steps, s.enabled from zone_schedules s "
                "join zones z on z.id = s.zone_id join control_profiles p on p.id = s.profile_id "
                "join sites x on x.id = z.site_id "
                "where x.slug = 'eastgate' and s.deleted_at is null "
                "order by z.name"
            )
        )
    ).all()
    assert [name for name, _, _ in rows] == ["Freezer 1", "Freezer 2", "Freezer 3", "Freezer 4"]
    for _, steps, enabled in rows:
        assert enabled
        assert [(s["at"], s["command"]) for s in steps if s["command"] == "start_defrost"] == [
            ("06:00", "start_defrost"),
            ("18:00", "start_defrost"),
        ]


async def test_eastgates_door_sensors_raise_an_alarm_when_a_door_opens(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door flood opens Eastgate's door sensors; without a rule it raised nothing, and the
    flood rule had nothing to count."""
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    rules = (
        await owner_conn.execute(
            text(
                "select dt.alarm_rules from device_types dt join tenants t on t.id = dt.tenant_id "
                "where t.slug = 'northwind-cold' and dt.name = 'Door sensor'"
            )
        )
    ).scalar_one()
    assert [(r["key"], r["condition"]) for r in rules] == [("door_open", "door.open == true")]
    # A second seed leaves them as they are.
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    again = (
        await owner_conn.execute(
            text(
                "select dt.alarm_rules from device_types dt join tenants t on t.id = dt.tenant_id "
                "where t.slug = 'northwind-cold' and dt.name = 'Door sensor'"
            )
        )
    ).scalar_one()
    assert again == rules
