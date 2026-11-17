import httpx
from sqlalchemy import select

from sentrel.db.session import system_session
from sentrel.identity.models import User
from tests.conftest import CliRunner
from tests.factories import make_user


def _create_user(email: str, password: str, *extra: str) -> list[str]:
    return [
        "admin",
        "create-user",
        "--email",
        email,
        "--password",
        password,
        "--display-name",
        "Someone",
        *extra,
    ]


async def test_create_platform_admin_then_login(
    cli_runner: CliRunner, client: httpx.AsyncClient
) -> None:
    result = await cli_runner.invoke(
        _create_user("  Root@Platform.Example ", "long enough password", "--platform-admin")
    )
    assert result.exit_code == 0, result.output
    async with system_session() as s:
        user = (await s.scalars(select(User))).one()
    assert user.email == "root@platform.example"
    assert user.is_platform_admin
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "root@platform.example", "password": "long enough password"},
    )
    assert login.status_code == 200


async def test_duplicate_email_exits_1(cli_runner: CliRunner) -> None:
    await make_user("dup@platform.example")
    result = await cli_runner.invoke(_create_user("DUP@platform.example", "long enough password"))
    assert result.exit_code == 1
    assert "already exists" in result.output
    assert len(result.output.strip().splitlines()) == 1


async def test_weak_password_exits_1(cli_runner: CliRunner) -> None:
    result = await cli_runner.invoke(_create_user("weak@platform.example", "123456789"))
    assert result.exit_code == 1
    assert "at least" in result.output
    assert len(result.output.strip().splitlines()) == 1
    async with system_session() as s:
        assert (await s.scalars(select(User))).all() == []


async def test_db_upgrade_at_head_succeeds(cli_runner: CliRunner) -> None:
    result = await cli_runner.invoke(["db", "upgrade"])
    assert result.exit_code == 0, result.output
