"""Command line: ``sentrel admin create-user``, ``sentrel db upgrade`` and ``sentrel seed``.

Settings come from the environment (``SENTREL_*``), read when a command runs, never at import.
"""

import asyncio
import os
import sys
from pathlib import Path
from typing import Annotated

import typer
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from sentrel import scheduler as scheduler_process
from sentrel.broker.forwarder import run_forwarder
from sentrel.db import engine as db_engine
from sentrel.db.session import system_session
from sentrel.errors import AppError
from sentrel.identity.models import User
from sentrel.identity.passwords import (
    hash_password,
    is_valid_email,
    normalize_email,
    validate_new_password,
)
from sentrel.schemas import NAME_MAX_LENGTH, name_adapter
from sentrel.seed import seed_demo
from sentrel.settings import Settings

app = typer.Typer(no_args_is_help=True, help="sentrel administration.")
admin_app = typer.Typer(no_args_is_help=True, help="Administer users.")
db_app = typer.Typer(no_args_is_help=True, help="Manage the database schema.")
app.add_typer(admin_app, name="admin")
app.add_typer(db_app, name="db")


class _DuplicateEmail(Exception):
    pass


def _fail(message: str) -> typer.Exit:
    typer.echo(message)
    return typer.Exit(code=1)


async def _create_user(email: str, password: str, display_name: str, platform_admin: bool) -> None:
    db_engine.configure(Settings().database_url)
    try:
        async with system_session() as session:
            exists = (
                await session.scalars(
                    select(User.id).where(User.email == email, User.deleted_at.is_(None))
                )
            ).first()
            if exists is not None:
                raise _DuplicateEmail
            session.add(
                User(
                    email=email,
                    password_hash=hash_password(password),
                    display_name=display_name,
                    is_platform_admin=platform_admin,
                )
            )
    finally:
        await db_engine.dispose_engines()


@admin_app.command("create-user")
def create_user(
    email: Annotated[str, typer.Option(help="Sign-in email.")],
    password: Annotated[
        str,
        typer.Option(
            prompt=True,
            hide_input=True,
            confirmation_prompt=True,
            help="At least 10 characters. Prompted for (hidden) when omitted.",
        ),
    ],
    display_name: Annotated[str, typer.Option(help="Name shown in the API, 1 to 80 characters.")],
    platform_admin: Annotated[bool, typer.Option(help="Grant platform administration.")] = False,
) -> None:
    """Create a user. The email is stored trimmed and lower-cased, the name trimmed."""
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        raise _fail(f"Not a valid email address: {email!r}")
    try:
        display_name = name_adapter.validate_python(display_name)
    except ValidationError:
        raise _fail(f"The display name must be 1 to {NAME_MAX_LENGTH} characters") from None
    try:
        validate_new_password(password)
    except AppError as exc:
        raise _fail(exc.message) from None
    try:
        asyncio.run(_create_user(normalized, password, display_name, platform_admin))
    except (_DuplicateEmail, IntegrityError):  # the index catches a race the pre-check missed
        raise _fail(f"A user with email {normalized} already exists") from None
    typer.echo(f"Created user {normalized}")


def _alembic_config() -> Config:
    """Use ``./alembic.ini`` when the working directory has one, else the repository root's.

    The root is found relative to this file, so it works from a source checkout (editable
    install); a built wheel does not ship the migrations.
    """
    here = Path(__file__).resolve()
    for candidate in (Path.cwd() / "alembic.ini", here.parents[2] / "alembic.ini"):
        if candidate.is_file():
            return Config(str(candidate))
    raise _fail("alembic.ini not found; run from the repository root")


@db_app.command("upgrade")
def upgrade() -> None:
    """Apply every migration (Alembic head), as the owner role."""
    command.upgrade(_alembic_config(), "head")
    typer.echo("Database is at head")


async def _seed(password: str) -> tuple[dict[str, int], list[str]]:
    db_engine.configure(Settings().database_url)
    try:
        async with system_session() as session:
            summary = await seed_demo(session, password)
    finally:
        await db_engine.dispose_engines()
    return summary.created, summary.sign_ins


@app.command("seed")
def seed() -> None:
    """Create the demo tenants, sites, zones and users that are missing (safe to re-run).

    Every seeded user gets the password in SENTREL_SEED_PASSWORD. Existing rows are left alone.
    """
    password = os.environ.get("SENTREL_SEED_PASSWORD")
    if not password:
        raise _fail("SENTREL_SEED_PASSWORD is required")
    try:
        validate_new_password(password)
    except AppError as exc:
        raise _fail(exc.message) from None
    created, sign_ins = asyncio.run(_seed(password))
    typer.echo("Created: " + ", ".join(f"{n} {kind}" for kind, n in created.items()))
    typer.echo("Sign in (password from SENTREL_SEED_PASSWORD) as:")
    for email in sign_ins:
        typer.echo(f"  {email}")


@app.command("scheduler")
def scheduler(
    once: Annotated[bool, typer.Option(help="Run the jobs once and exit.")] = False,
    interval: Annotated[
        float, typer.Option(min=1, help="Seconds between runs.")
    ] = scheduler_process.DEFAULT_INTERVAL_S,
) -> None:
    """Call the API's partition maintenance now and then every interval."""
    try:
        ok = asyncio.run(scheduler_process.run(Settings(), once=once, interval_s=interval))
    except KeyboardInterrupt:
        return
    if not ok:
        raise typer.Exit(code=1)


@app.command("forwarder")
def forwarder() -> None:
    """Subscribe to the broker's uplink topics and forward each message to the API."""
    # aiomqtt needs add_reader, which the default Windows Proactor loop lacks.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        asyncio.run(run_forwarder(Settings()), loop_factory=loop_factory)
    except KeyboardInterrupt:
        return
