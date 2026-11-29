import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.broker.credentials import secret_matches
from sentrel.identity.service_keys import key_matches
from tests.conftest import CliRunner

PASSWORD = "seed-password-for-tests"
VIEWER_PASSWORD = "seed-viewer-password-for-tests"
TABLES = ("tenants", "sites", "zones", "users", "memberships")


async def _counts(conn: AsyncConnection) -> dict[str, int]:
    return {
        t: (await conn.execute(text(f"select count(*) from {t}"))).scalar_one()  # noqa: S608
        for t in TABLES
    }


async def _ids(conn: AsyncConnection) -> set[object]:
    ids: set[object] = set()
    for table in TABLES:
        ids |= set((await conn.scalars(text(f"select id from {table}"))).all())  # noqa: S608
    return ids


async def test_seed_creates_expected_shape(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    assert await _counts(owner_conn) == {
        "tenants": 2,
        "sites": 4,
        "zones": 12,
        "users": 5,
        "memberships": 4,
    }
    assert PASSWORD not in result.output
    site_slugs = []
    for tenant in ("northwind-cold", "harbour-foods"):
        email = f"admin@{tenant}.example"
        assert email in result.output
        login = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        assert login.status_code == 200, login.text
        sites = await client.get(
            "/api/v1/sites", headers={"Authorization": f"Bearer {login.json()['accessToken']}"}
        )
        items = sites.json()["items"]
        assert len(items) == 2
        site_slugs.append({i["slug"] for i in items})
    assert not site_slugs[0] & site_slugs[1]
    platform = await client.post(
        "/api/v1/auth/login", json={"email": "platform@sentrel.example", "password": PASSWORD}
    )
    assert platform.status_code == 200


async def test_seed_twice_is_a_no_op(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    counts, ids = await _counts(owner_conn), await _ids(owner_conn)
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert await _counts(owner_conn) == counts
    assert await _ids(owner_conn) == ids


async def test_seed_without_password_env_exits_1(cli_runner: CliRunner) -> None:
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 1
    assert "SENTREL_SEED_PASSWORD" in result.output
    assert len(result.output.strip().splitlines()) == 1


async def test_seed_with_weak_password_exits_1(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", "short")
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 1
    assert len(result.output.strip().splitlines()) == 1
    assert (await _counts(owner_conn))["tenants"] == 0


async def _catalogue(conn: AsyncConnection) -> dict[str, set[object]]:
    queries = {
        "types": "select id from device_types",
        "gateways": "select id from gateways",
        "devices": "select id from devices",
        "channels": "select id from channels",
    }
    return {k: set((await conn.scalars(text(q))).all()) for k, q in queries.items()}


async def test_seed_creates_catalogue_shape(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output

    async def one(sql: str) -> int:
        return int((await owner_conn.execute(text(sql))).scalar_one())

    assert await one("select count(*) from device_types") == 6
    assert await one("select count(*) from gateways") == 21
    assert await one("select count(*) from gateways where kind = 'physical'") == 4
    assert await one("select count(*) from gateways where kind = 'self_reporting'") == 13
    assert await one("select count(*) from gateways where kind = 'vendor_cloud'") == 4
    assert await one("select count(*) from devices") == 37
    # Physical gateways are named after their site; devices after their site and zone.
    assert await one("select count(*) from gateways where hardware_id = 'gw-quayside-hub'") == 1
    ids = set((await owner_conn.scalars(text("select external_id from devices"))).all())
    assert "quayside-hub-1-rs" in ids and "junction-crossdock-3-rc" in ids
    # Every device has exactly the channels its type declares.
    rows = (
        await owner_conn.execute(
            text(
                "select t.name, d.id, array_agg(c.key order by c.key) "
                "from devices d join device_types t on t.id = d.device_type_id "
                "join channels c on c.device_id = d.id group by t.name, d.id"
            )
        )
    ).all()
    assert len(rows) == 37
    expected = {
        "Room sensor": ["air.humidity", "air.temperature", "door.open"],
        "Refrigeration controller": [
            "compressor.running",
            "control.setpoint",
            "defrost.active",
            "evaporator.temperature",
        ],
        "Door camera": ["camera.online"],
    }
    for name, _device_id, keys in rows:
        assert keys == expected[name]
    # Room sensors share their site's gateway; controllers report through their own.
    shared = await one(
        "select count(*) from devices d join gateways g on g.id = d.gateway_id "
        "where d.external_id like '%-rs' and g.kind = 'physical'"
    )
    own = await one(
        "select count(*) from devices d join gateways g on g.id = d.gateway_id "
        "where d.external_id like '%-rc' and g.kind = 'self_reporting'"
    )
    assert (shared, own) == (12, 12)
    units = set(
        (
            await owner_conn.scalars(
                text("select distinct unit from channels where data_type = 'number'")
            )
        ).all()
    )
    assert units == {"°C", "%"}


async def test_seed_twice_is_still_a_no_op(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    before = await _catalogue(owner_conn)
    assert [len(v) for v in before.values()] == [6, 21, 37, 18 * 3 + 18 * 4 + 1]
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert await _catalogue(owner_conn) == before


async def test_seed_writes_simulator_config_and_rotates(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    monkeypatch.setenv("SENTREL_BROKER_URL", "mqtt://broker.test:1999")
    path = tmp_path / "var" / "simulator.json"
    result = await cli_runner.invoke(["seed", "--simulator-config", str(path)])
    assert result.exit_code == 0, result.output
    assert str(path) in result.output
    first = json.loads(path.read_text(encoding="utf-8"))
    for gateway in first["gateways"]:
        assert gateway["password"] not in result.output

    assert first["brokerUrl"] == "mqtt://broker.test:1999"
    gateways = first["gateways"]
    assert len(gateways) == 17
    assert sorted(g["kind"] for g in gateways).count("physical") == 4
    assert sum(len(g["devices"]) for g in gateways) == 25
    rows = {
        str(r.id): r
        for r in (
            await owner_conn.execute(text("select id, kind, broker_secret_hash from gateways"))
        ).all()
    }
    for gateway in gateways:
        row = rows[gateway["gatewayId"]]
        assert gateway["kind"] == row.kind
        assert gateway["password"].startswith("gk_") and len(gateway["password"]) == 46
        assert secret_matches(gateway["password"], row.broker_secret_hash)
    by_device = {d["externalId"]: d for g in gateways for d in g["devices"]}
    device_ids = {
        d["externalId"]: (str(d["id"]), str(d["zoneId"]), str(d["siteId"]))
        for d in (
            await owner_conn.execute(
                text(
                    'select d.id, d.external_id as "externalId", d.zone_id as "zoneId", '
                    'z.site_id as "siteId" from devices d join zones z on z.id = d.zone_id'
                )
            )
        ).mappings()
    }
    assert by_device["quayside-hub-1-rs"] == {
        "deviceId": device_ids["quayside-hub-1-rs"][0],
        "zoneId": device_ids["quayside-hub-1-rs"][1],
        "siteId": device_ids["quayside-hub-1-rs"][2],
        "externalId": "quayside-hub-1-rs",
        "decoder": "coldroom_v1",
        "channels": [
            {"key": "air.temperature", "dataType": "number"},
            {"key": "air.humidity", "dataType": "number"},
            {"key": "door.open", "dataType": "boolean"},
        ],
    }
    assert by_device["quayside-hub-1-rc"]["decoder"] == "passthrough"
    assert len(by_device["quayside-hub-1-rc"]["channels"]) == 4
    decoders = dict(
        (await owner_conn.execute(text("select distinct name, decoder from device_types"))).all()
    )
    assert decoders == {
        "Room sensor": "coldroom_v1",
        "Refrigeration controller": "passthrough",
        "Door camera": "passthrough",
    }

    # Running it again rotates every credential: the old passwords stop matching.
    again = await cli_runner.invoke(["seed", "--simulator-config", str(path)])
    assert again.exit_code == 0, again.output
    second = {
        g["gatewayId"]: g["password"] for g in json.loads(path.read_text("utf-8"))["gateways"]
    }
    hashes = dict(
        (await owner_conn.execute(text("select id::text, broker_secret_hash from gateways"))).all()
    )
    for gateway in gateways:
        new = second[gateway["gatewayId"]]
        assert new != gateway["password"]
        assert secret_matches(new, hashes[gateway["gatewayId"]])
        assert not secret_matches(gateway["password"], hashes[gateway["gatewayId"]])


async def test_seed_moves_a_phase_2_room_sensor_type_to_coldroom_v1(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    await owner_conn.execute(text("update device_types set decoder = 'passthrough'"))
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    decoders = set(
        (
            await owner_conn.execute(
                text("select decoder from device_types where name = 'Room sensor'")
            )
        ).scalars()
    )
    assert decoders == {"coldroom_v1"}


ROOM_RULES = [
    {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
    {"key": "temp_low", "condition": "air.temperature < 0", "severity": "minor"},
    {"key": "door_open", "condition": "door.open == true", "severity": "warning"},
]
CONTROLLER_RULES = [
    {"key": "evaporator_warm", "condition": "evaporator.temperature > -5", "severity": "major"}
]


def _canon(rules: object) -> str:
    return json.dumps(rules, sort_keys=True)


async def _type_settings(conn: AsyncConnection) -> dict[str, set[str]]:
    rows = await conn.execute(
        text(
            "select name, alarm_rules::text, reporting_interval_seconds, stale_after_seconds "
            "from device_types"
        )
    )
    out: dict[str, set[str]] = {}
    for name, rules, interval, stale in rows:
        out.setdefault(name, set()).add(f"{_canon(json.loads(rules))}|{interval}|{stale}")
    return out


async def test_seed_adds_rules_idempotently(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    expected = {
        "Room sensor": {f"{_canon(ROOM_RULES)}|60|None"},
        "Refrigeration controller": {f"{_canon(CONTROLLER_RULES)}|60|None"},
        "Door camera": {"[]|None|None"},
    }
    assert await _type_settings(owner_conn) == expected
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _type_settings(owner_conn) == expected

    # A seeded type that predates the rules (no rules, no interval) gains them on the next run.
    await owner_conn.execute(
        text("update device_types set alarm_rules = '[]', reporting_interval_seconds = null")
    )
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _type_settings(owner_conn) == expected

    # An operator's own rules (or a type they already tuned) are never clobbered.
    custom = '[{"key": "mine", "condition": "air.temperature > 20", "severity": "critical"}]'
    await owner_conn.execute(
        text("update device_types set alarm_rules = cast(:r as jsonb), stale_after_seconds = 900"),
        {"r": custom},
    )
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    kept = await _type_settings(owner_conn)
    kept.pop("Door camera")  # has no seeded rules, so the update above only set its stale-after
    assert all(v == {f"{_canon(json.loads(custom))}|60|900"} for v in kept.values()), kept


async def test_seed_leaves_operator_silence_settings_alone(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    # Rules removed, silence tuned by an operator (stale 30 s, no interval: an interval of 60
    # would break stale_after >= interval).
    await owner_conn.execute(
        text(
            "update device_types set alarm_rules = '[]', reporting_interval_seconds = null, "
            "stale_after_seconds = 30 where name = 'Room sensor'"
        )
    )
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    row = (
        await owner_conn.execute(
            text(
                "select alarm_rules::text, reporting_interval_seconds, stale_after_seconds "
                "from device_types where name = 'Room sensor' order by id"
            )
        )
    ).first()
    assert json.loads(row[0]) == ROOM_RULES or sorted(
        json.loads(row[0]), key=lambda r: r["key"]
    ) == sorted(ROOM_RULES, key=lambda r: r["key"])
    assert (row[1], row[2]) == (None, 30)

    # A type with an interval of its own keeps it too.
    await owner_conn.execute(
        text(
            "update device_types set alarm_rules = '[]', reporting_interval_seconds = 120, "
            "stale_after_seconds = null where name = 'Room sensor'"
        )
    )
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    interval = (
        (
            await owner_conn.execute(
                text(
                    "select reporting_interval_seconds from device_types where name = 'Room sensor'"
                )
            )
        )
        .scalars()
        .first()
    )
    assert interval == 120


async def test_seed_skips_rules_whose_channel_an_operator_removed(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    # An operator removed every rule and the door channel from the room sensor type.
    await owner_conn.execute(
        text(
            "update device_types set alarm_rules = '[]', channels = ("
            "  select jsonb_agg(c) from jsonb_array_elements(channels) c"
            "  where c->>'key' <> 'door.open'"
            ") where name = 'Room sensor'"
        )
    )
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    assert "Room sensor" in result.output and "door.open" in result.output
    settings = await _type_settings(owner_conn)
    assert all(v.startswith("[]|") for v in settings["Room sensor"]), settings
    assert settings["Refrigeration controller"] == {f"{_canon(CONTROLLER_RULES)}|60|None"}


VENDOR_TABLES = ("vendor_integrations", "gateways", "devices", "channels")


async def _vendor_counts(conn: AsyncConnection) -> dict[str, int]:
    return {
        t: (await conn.execute(text(f"select count(*) from {t}"))).scalar_one()  # noqa: S608
        for t in VENDOR_TABLES
    }


async def test_seed_vendor_lane_idempotent(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    first = await cli_runner.invoke(["seed"])
    assert first.exit_code == 0, first.output
    counts = await _vendor_counts(owner_conn)
    ids = set((await owner_conn.scalars(text("select id from vendor_integrations"))).all())
    assert counts["vendor_integrations"] == 4  # 2 tenants x 2 vendors
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert await _vendor_counts(owner_conn) == counts
    assert set((await owner_conn.scalars(text("select id from vendor_integrations"))).all()) == ids

    rows = (
        await owner_conn.execute(
            text(
                "select i.vendor, i.credential_ref, i.base_url, s.slug, g.kind, g.transport, "
                "array_agg(d.external_id order by d.external_id), t.slug "
                "from vendor_integrations i join gateways g on g.integration_id = i.id "
                "join sites s on s.id = g.site_id join tenants t on t.id = i.tenant_id "
                "join devices d on d.gateway_id = g.id "
                "group by i.vendor, i.credential_ref, i.base_url, s.slug, g.kind, g.transport, "
                "t.slug order by t.slug, i.vendor"
            )
        )
    ).all()
    assert [r[:6] for r in rows] == [
        ("chillnet", "CHILLNET_DEMO", "http://localhost:9102", "bayfront-warehouse")
        + ("vendor_cloud", "vendor_api"),
        ("polarbase", "POLARBASE_DEMO", "http://localhost:9101", "bayfront-warehouse")
        + ("vendor_cloud", "vendor_api"),
        ("chillnet", "CHILLNET_DEMO", "http://localhost:9102", "quayside-hub")
        + ("vendor_cloud", "vendor_api"),
        ("polarbase", "POLARBASE_DEMO", "http://localhost:9101", "quayside-hub")
        + ("vendor_cloud", "vendor_api"),
    ]
    assert rows[1][6] == ["pb-fridge-1", "pb-room-1", "pb-room-2"]
    assert rows[0][6] == ["cn-fridge-1", "cn-fridge-2", "cn-room-1"]
    # Vendor gateways are not broker gateways: the simulator config is unchanged.
    assert (
        await owner_conn.scalar(text("select count(*) from gateways where transport = 'broker'"))
    ) == 17


async def test_seed_fakevendor_config_matches_seeded_devices(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    out = tmp_path / "fakevendors"
    result = await cli_runner.invoke(["seed", "--fakevendor-config", str(out)])
    assert result.exit_code == 0, result.output
    for slug, ref in (("polarbase", "POLARBASE_DEMO"), ("chillnet", "CHILLNET_DEMO")):
        config = json.loads((out / f"{slug}.json").read_text("utf-8"))
        assert len(config["secret"]) >= 32
        assert config["secret"] not in result.output  # never printed unless asked
        assert f"SENTREL_VENDOR_SECRET_{ref}" in result.output
        listed = {d["vendor_id"] for d in config["devices"]}
        seeded = set(
            (
                await owner_conn.scalars(
                    text(
                        "select d.external_id from devices d "
                        "join gateways g on g.id = d.gateway_id "
                        "join vendor_integrations i on i.id = g.integration_id "
                        "where i.vendor = :v"
                    ),
                    {"v": slug},
                )
            ).all()
        )
        assert listed == seeded
    assert (out / "polarbase.json").stat().st_mode & 0o077 == 0

    # A second run keeps the secrets, so exported environment lines stay valid.
    before = (out / "polarbase.json").read_text("utf-8")
    again = await cli_runner.invoke(["seed", "--fakevendor-config", str(out), "--show-secrets"])
    assert again.exit_code == 0, again.output
    assert (out / "polarbase.json").read_text("utf-8") == before
    secret = json.loads(before)["secret"]
    assert f"export SENTREL_VENDOR_SECRET_POLARBASE_DEMO={secret}" in again.output
    assert f"export SENTREL_VENDOR_SECRET_POLARBASE_DEMO=$(jq -r .secret {out}/polarbase.json)" in (
        result.output
    )

    # A file left world-readable (by hand, or an older seed) is tightened on the next write.
    (out / "polarbase.json").chmod(0o644)
    tightened = await cli_runner.invoke(["seed", "--fakevendor-config", str(out)])
    assert tightened.exit_code == 0, tightened.output
    assert (out / "polarbase.json").stat().st_mode & 0o077 == 0


async def _base_urls(conn: AsyncConnection) -> dict[tuple[str, str], str]:
    rows = await conn.execute(
        text(
            "select t.slug, i.vendor, i.base_url from vendor_integrations i "
            "join tenants t on t.id = i.tenant_id"
        )
    )
    return {(r[0], r[1]): r[2] for r in rows}


async def test_seed_points_demo_integrations_at_a_base_url_template(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    template = ["--fakevendor-base-url-template", "http://fake-{slug}.internal:{port}"]
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert set((await _base_urls(owner_conn)).values()) == {
        "http://localhost:9101",
        "http://localhost:9102",
    }
    # An operator's own URL is never replaced; integrations still on the local default move.
    await owner_conn.execute(
        text(
            "update vendor_integrations set base_url = 'http://edited.example:1' where "
            "vendor = 'chillnet' and tenant_id = (select id from tenants where slug = :t)"
        ),
        {"t": "northwind-cold"},
    )
    moved = await cli_runner.invoke(["seed", *template])
    assert moved.exit_code == 0, moved.output
    urls = await _base_urls(owner_conn)
    assert urls[("northwind-cold", "chillnet")] == "http://edited.example:1"
    assert urls[("northwind-cold", "polarbase")] == "http://fake-polarbase.internal:9101"
    assert urls[("harbour-foods", "chillnet")] == "http://fake-chillnet.internal:9102"
    assert "now points at http://fake-polarbase.internal:9101" in moved.output
    # Without the flag, a templated URL is not the default any more: nothing moves back.
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _base_urls(owner_conn) == urls
    assert (await _vendor_counts(owner_conn))["vendor_integrations"] == 4


async def test_seed_rejects_a_bad_base_url_template(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    result = await cli_runner.invoke(["seed", "--fakevendor-base-url-template", "http://{host}"])
    assert result.exit_code == 1
    assert "{slug}" in result.output and "{port}" in result.output


async def test_seed_fakevendor_secret_comes_from_the_environment_when_set(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    out = tmp_path / "fakevendors"
    assert (await cli_runner.invoke(["seed", "--fakevendor-config", str(out)])).exit_code == 0
    chillnet = json.loads((out / "chillnet.json").read_text("utf-8"))["secret"]
    # The API resolves SENTREL_VENDOR_SECRET_<ref>; set there, the fake must hold the same value,
    # even over a secret an earlier run wrote.
    monkeypatch.setenv(
        "SENTREL_VENDOR_SECRET_POLARBASE_DEMO", "zorblat-shared-vendor-secret-0123456789"
    )
    result = await cli_runner.invoke(["seed", "--fakevendor-config", str(out)])
    assert result.exit_code == 0, result.output
    polarbase = json.loads((out / "polarbase.json").read_text("utf-8"))["secret"]
    assert polarbase == "zorblat-shared-vendor-secret-0123456789"
    assert json.loads((out / "chillnet.json").read_text("utf-8"))["secret"] == chillnet


async def test_seed_reuses_a_renamed_demo_integration(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    await owner_conn.execute(text("update vendor_integrations set name = 'Renamed ' || id::text"))
    again = await cli_runner.invoke(["seed"])
    assert again.exit_code == 0, again.output
    assert (await _vendor_counts(owner_conn))["vendor_integrations"] == 4


async def test_seed_show_secrets_needs_fakevendor_config(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    result = await cli_runner.invoke(["seed", "--show-secrets"])
    assert result.exit_code == 1
    assert "--fakevendor-config" in result.output


async def _control_state(conn: AsyncConnection) -> dict[str, object]:
    async def rows(sql: str) -> list[tuple[object, ...]]:
        return [tuple(r) for r in (await conn.execute(text(sql))).all()]

    return {
        "commands": await rows(
            "select name, commands::text from device_types order by tenant_id, name"
        ),
        "profiles": await rows("select id, name, steps::text from control_profiles"),
        "schedules": await rows("select id, zone_id, profile_id, enabled from zone_schedules"),
        "events": await rows("select id, site_id from site_write_lock_events"),
        "unlocked": await rows("select slug from sites where not write_locked order by slug"),
    }


async def test_seed_control_idempotent(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    first = await _control_state(owner_conn)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _control_state(owner_conn) == first

    # Only the controller type declares commands, exactly the two the demo needs.
    by_type: dict[str, set[str]] = {}
    for name, declared in first["commands"]:  # type: ignore[attr-defined]
        by_type.setdefault(name, set()).add(declared)
    assert by_type["Room sensor"] == {"[]"}
    assert len(by_type["Refrigeration controller"]) == 1
    declared = json.loads(next(iter(by_type["Refrigeration controller"])))
    assert [(c["name"], c["params"]) for c in declared] == [
        ("set_setpoint", [{"key": "value", "dataType": "number", "min": -30, "max": 10}]),
        ("start_defrost", []),
    ]

    # One site is armed: the first of the first tenant, by one event from that tenant's admin.
    assert first["unlocked"] == [("quayside-hub",)]
    event = (
        await owner_conn.execute(
            text(
                "select e.locked_before, e.locked_after, e.changed_by_principal_id, u.email, "
                "s.slug from site_write_lock_events e join sites s on s.id = e.site_id "
                "join users u on u.id = e.changed_by_user_id"
            )
        )
    ).all()
    assert [tuple(r) for r in event] == [
        (True, False, None, "admin@northwind-cold.example", "quayside-hub")
    ]

    # One profile, with its two steps, and one schedule in the armed site's first zone.
    profile = (
        await owner_conn.execute(
            text(
                "select p.name, p.steps, t.name from control_profiles p join device_types t "
                "on t.id = p.device_type_id"
            )
        )
    ).all()
    assert [tuple(r) for r in profile] == [
        (
            "Night setback",
            [
                {"at": "06:00", "command": "set_setpoint", "params": {"value": -20}},
                {"at": "22:00", "command": "set_setpoint", "params": {"value": -18}},
            ],
            "Refrigeration controller",
        )
    ]
    zone = (
        await owner_conn.execute(
            text(
                "select z.name, s.slug, zs.enabled from zone_schedules zs "
                "join zones z on z.id = zs.zone_id join sites s on s.id = z.site_id"
            )
        )
    ).all()
    assert [tuple(r) for r in zone] == [("Blast Freezer 1", "quayside-hub", True)]


async def test_seed_control_never_undoes_an_operator(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    # The operator locks the armed site again and changes a type's commands.
    await owner_conn.execute(text("update sites set write_locked = true"))
    mine = '[{"name": "reboot", "params": []}]'
    await owner_conn.execute(
        text(
            "update device_types set commands = cast(:c as jsonb) "
            "where name = 'Refrigeration controller'"
        ),
        {"c": mine},
    )
    before = await _control_state(owner_conn)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    assert await _control_state(owner_conn) == before
    assert before["unlocked"] == []


async def test_seed_blobs_events_idempotent(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    config_path = tmp_path / "simulator.json"
    first = await cli_runner.invoke(["seed", "--simulator-config", str(config_path)])
    assert first.exit_code == 0, first.output

    async def rows(sql: str) -> list[Any]:
        return list((await owner_conn.execute(text(sql))).all())

    (camera_type,) = await rows(
        "select t.decoder, tn.slug from device_types t join tenants tn on tn.id = t.tenant_id "
        "where t.name = 'Door camera' and tn.slug = 'northwind-cold'"
    )
    assert camera_type.decoder == "passthrough"
    cameras = await rows(
        "select d.id, s.slug, tn.slug as tenant from devices d "
        "join device_types t on t.id = d.device_type_id "
        "join zones z on z.id = d.zone_id join sites s on s.id = z.site_id "
        "join tenants tn on tn.id = d.tenant_id where t.name = 'Door camera'"
    )
    assert [(c.tenant, c.slug) for c in cameras] == [("northwind-cold", "quayside-hub")]

    # The simulator announces snapshots for the camera, and only for it.
    config = json.loads(config_path.read_text(encoding="utf-8"))
    simulated = [d for g in config["gateways"] for d in g["devices"] if "snapshotEvery" in d]
    assert [(d["deviceId"], d["snapshotEvery"]) for d in simulated] == [(str(cameras[0].id), 3)]

    # One service key, holding exactly the two write scopes, printed once.
    keys = await rows(
        "select name, scopes, key_hash, revoked_at from service_principals "
        "where name = 'demo-camera'"
    )
    assert [(k.name, sorted(k.scopes), k.revoked_at) for k in keys] == [
        ("demo-camera", ["blobs:write", "events:write"], None)
    ]
    printed = re.findall(r"export SENTREL_SIMULATOR_SERVICE_KEY=(sk_\S+)", first.output)
    assert len(printed) == 1
    assert key_matches(printed[0], keys[0].key_hash)

    before = {
        "devices": await rows("select id from devices order by id"),
        "types": await rows("select id from device_types order by id"),
        "keys": await rows("select id, key_hash from service_principals"),
    }
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert "sk_" not in second.output
    assert "already exists" in second.output
    after = {
        "devices": await rows("select id from devices order by id"),
        "types": await rows("select id from device_types order by id"),
        "keys": await rows("select id, key_hash from service_principals"),
    }
    assert after == before


async def test_seed_mcp_key_idempotent_printed_once(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    first = await cli_runner.invoke(["seed"])
    assert first.exit_code == 0, first.output

    async def keys() -> list[Any]:
        sql = (
            "select p.id, p.name, p.scopes, p.key_hash, p.revoked_at, t.slug "
            "from service_principals p join tenants t on t.id = p.tenant_id "
            "where p.name = 'demo-mcp'"
        )
        return list((await owner_conn.execute(text(sql))).all())

    (key,) = await keys()
    assert key.slug == "northwind-cold"
    assert sorted(key.scopes) == ["alarms:read", "hierarchy:read", "mcp:use", "telemetry:read"]
    assert key.revoked_at is None
    printed = re.findall(r"export SENTREL_MCP_SERVICE_KEY=(sk_\S+)", first.output)
    assert len(printed) == 1
    assert key_matches(printed[0], key.key_hash)

    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert "SENTREL_MCP_SERVICE_KEY" not in second.output
    assert "service key 'demo-mcp' of northwind-cold already exists" in second.output
    assert await keys() == [key]


def _public_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A public deploy's environment (made-up values): the seed's output lands in its logs."""
    monkeypatch.setenv("SENTREL_ENV", "public")
    for name, fill in (
        ("JWT", "j"),
        ("FORWARDER", "f"),
        ("BROKER_AUTH", "b"),
        ("SCHEDULER", "s"),
        ("COMMANDER", "c"),
        ("BLOB_SIGNING", "l"),
    ):
        monkeypatch.setenv(f"SENTREL_{name}_SECRET", fill * 40)
    monkeypatch.setenv("SENTREL_MCP_ALLOWED_ORIGINS", '["https://zorbic.example.net"]')
    monkeypatch.setenv("SENTREL_VENDOR_ALLOWED_HOSTS", '["fakevendor-quux"]')
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", VIEWER_PASSWORD)


async def test_public_seed_never_prints_a_key_value(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public_env(monkeypatch)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    keys = (await owner_conn.execute(text("select count(*) from service_principals"))).scalar_one()
    assert keys == 2  # the demo keys exist; only their values stay out of the logs
    assert "sk_" not in result.output
    assert "export SENTREL_SIMULATOR_SERVICE_KEY" not in result.output
    assert "export SENTREL_MCP_SERVICE_KEY" not in result.output
    assert result.output.count("POST /api/v1/service-principals") == 2


async def test_public_seed_refuses_show_secrets(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _public_env(monkeypatch)
    out = tmp_path / "fakevendors"
    result = await cli_runner.invoke(["seed", "--fakevendor-config", str(out), "--show-secrets"])
    assert result.exit_code == 1
    assert "--show-secrets" in result.output and "local" in result.output
    assert not out.exists()


async def test_public_seed_refuses_the_demo_password(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public_env(monkeypatch)
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", "demo-password")
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code != 0
    assert "seed_password" in str(result.exception) + result.output


async def _signs_in(client: httpx.AsyncClient, email: str, password: str) -> bool:
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    return r.status_code == 200


ADMIN_HEADING = "Sign in (password from SENTREL_SEED_PASSWORD) as:"
VIEWER_HEADING = "Sign in (password from SENTREL_SEED_VIEWER_PASSWORD) as:"
EXISTING_HEADING = "Already existed, password unchanged:"


def _sign_in_groups(output: str) -> dict[str, set[str]]:
    """The seed's printed sign-in summary: heading -> the emails listed under it."""
    groups: dict[str, set[str]] = {}
    current: set[str] | None = None
    for line in output.splitlines():
        if line in (ADMIN_HEADING, VIEWER_HEADING, EXISTING_HEADING):
            current = groups.setdefault(line, set())
        elif current is not None and line.startswith("  ") and "@" in line:
            current.add(line.strip())
        else:
            current = None
    return groups


ADMINS = ("platform@sentrel.example", "admin@northwind-cold.example", "admin@harbour-foods.example")
VIEWERS = ("viewer@northwind-cold.example", "viewer@harbour-foods.example")


async def test_seed_viewer_password_applies_to_viewers_only(
    cli_runner: CliRunner, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", VIEWER_PASSWORD)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    assert VIEWER_PASSWORD not in result.output
    assert "SENTREL_SEED_VIEWER_PASSWORD" in result.output  # names where viewers' comes from
    for email in ADMINS:
        assert await _signs_in(client, email, PASSWORD), email
        assert not await _signs_in(client, email, VIEWER_PASSWORD), email
    for email in VIEWERS:
        assert await _signs_in(client, email, VIEWER_PASSWORD), email
        assert not await _signs_in(client, email, PASSWORD), email
    assert _sign_in_groups(result.output) == {
        ADMIN_HEADING: set(ADMINS),
        VIEWER_HEADING: set(VIEWERS),
    }
    # Existing users keep their passwords, and the summary says so.
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", "another-viewer-password")
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert _sign_in_groups(second.output) == {EXISTING_HEADING: {*ADMINS, *VIEWERS}}
    for email in VIEWERS:
        assert await _signs_in(client, email, VIEWER_PASSWORD), email


async def test_reseed_with_a_new_viewer_password_never_claims_existing_viewers_have_it(
    cli_runner: CliRunner, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database seeded before the viewer password: its viewers still hold the seed one."""
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    first = await cli_runner.invoke(["seed"])
    assert _sign_in_groups(first.output) == {ADMIN_HEADING: {*ADMINS, *VIEWERS}}
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", VIEWER_PASSWORD)
    second = await cli_runner.invoke(["seed"])
    assert second.exit_code == 0, second.output
    assert _sign_in_groups(second.output) == {EXISTING_HEADING: {*ADMINS, *VIEWERS}}
    assert VIEWER_HEADING not in second.output
    assert await _signs_in(client, VIEWERS[0], PASSWORD)
    assert not await _signs_in(client, VIEWERS[0], VIEWER_PASSWORD)


async def test_seed_without_viewer_password_gives_viewers_the_seed_password(
    cli_runner: CliRunner, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", "")  # compose's demo passes it empty
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    for email in (*ADMINS, *VIEWERS):
        assert await _signs_in(client, email, PASSWORD), email


async def test_seed_with_weak_viewer_password_exits_1(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", "short")
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 1
    assert "SENTREL_SEED_VIEWER_PASSWORD" in result.output
    assert (await _counts(owner_conn))["tenants"] == 0


@pytest.mark.parametrize(
    ("viewer", "needle"),
    [(PASSWORD, "differ"), ("ninechars", "10 characters"), (None, "required")],
)
async def test_public_seed_refuses_equal_or_short_viewer_password(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    viewer: str | None,
    needle: str,
) -> None:
    _public_env(monkeypatch)
    if viewer is None:
        monkeypatch.delenv("SENTREL_SEED_VIEWER_PASSWORD")
    else:
        monkeypatch.setenv("SENTREL_SEED_VIEWER_PASSWORD", viewer)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code != 0
    message = str(result.exception) + result.output
    assert "seed_viewer_password" in message and needle in message
    assert (await _counts(owner_conn))["tenants"] == 0


async def test_public_seed_accepts_a_separate_viewer_password(
    cli_runner: CliRunner, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public_env(monkeypatch)
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    assert await _signs_in(client, VIEWERS[0], VIEWER_PASSWORD)
    assert not await _signs_in(client, VIEWERS[0], PASSWORD)
