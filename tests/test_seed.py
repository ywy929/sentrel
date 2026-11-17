import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import CliRunner

PASSWORD = "seed-password-for-tests"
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
