import httpx
import pytest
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


async def _no_users() -> None:
    async with system_session() as s:
        assert (await s.scalars(select(User))).all() == []


async def test_invalid_email_exits_1(cli_runner: CliRunner) -> None:
    for email in ("   ", "no-at-sign"):
        result = await cli_runner.invoke(_create_user(email, "long enough password"))
        assert result.exit_code == 1, email
        assert "email" in result.output
        assert len(result.output.strip().splitlines()) == 1
    await _no_users()


async def test_blank_or_overlong_display_name_exits_1(cli_runner: CliRunner) -> None:
    for name in ("   ", "x" * 81):
        args = _create_user("p@platform.example", "long enough password")
        args[args.index("Someone")] = name
        result = await cli_runner.invoke(args)
        assert result.exit_code == 1, name
        assert "name" in result.output
        assert len(result.output.strip().splitlines()) == 1
    await _no_users()


async def test_display_name_is_stored_trimmed(cli_runner: CliRunner) -> None:
    args = _create_user("p@platform.example", "long enough password")
    args[args.index("Someone")] = "  Pat  "
    assert (await cli_runner.invoke(args)).exit_code == 0
    async with system_session() as s:
        assert (await s.scalars(select(User.display_name))).one() == "Pat"


async def test_password_is_prompted_when_omitted(
    cli_runner: CliRunner, client: httpx.AsyncClient
) -> None:
    args = ["admin", "create-user", "--email", "p@platform.example", "--display-name", "Pat"]
    password = "prompted password"
    result = await cli_runner.invoke([*args, "--platform-admin"], input=f"{password}\n{password}\n")
    assert result.exit_code == 0, result.output
    assert "Password" in result.output
    assert password not in result.output  # hidden input is not echoed
    login = await client.post(
        "/api/v1/auth/login", json={"email": "p@platform.example", "password": password}
    )
    assert login.status_code == 200


async def test_db_upgrade_at_head_succeeds(cli_runner: CliRunner) -> None:
    result = await cli_runner.invoke(["db", "upgrade"])
    assert result.exit_code == 0, result.output


async def test_scheduler_command_passes_options(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[bool, float, float, float, float, float]] = []

    async def fake_run(
        settings: object,
        *,
        once: bool,
        maintenance_interval_s: float,
        sweep_interval_s: float,
        pull_interval_s: float,
        tick_interval_s: float,
        events_interval_s: float,
    ) -> bool:
        calls.append(
            (
                once,
                maintenance_interval_s,
                sweep_interval_s,
                pull_interval_s,
                tick_interval_s,
                events_interval_s,
            )
        )
        return True

    monkeypatch.setattr("sentrel.scheduler.run", fake_run)
    result = await cli_runner.invoke(
        [
            "scheduler",
            "--once",
            "--maintenance-interval",
            "30",
            "--sweep-interval",
            "15",
            "--pull-interval",
            "20",
            "--tick-interval",
            "25",
            "--events-interval",
            "35",
        ]
    )
    assert result.exit_code == 0, result.output
    # --interval stays as an alias of --maintenance-interval.
    result = await cli_runner.invoke(["scheduler", "--interval", "40"])
    assert result.exit_code == 0, result.output
    assert calls == [
        (True, 30.0, 15.0, 20.0, 25.0, 35.0),
        (False, 40.0, 60.0, 60.0, 60.0, 300.0),
    ]
