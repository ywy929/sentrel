"""Command line: administration (``admin``, ``db``, ``seed``), the broker lane's processes
(``forwarder``, ``scheduler``, ``simulate``), the simulator's scenarios (``scenario``) and the
assistant's checks against the real model (``assistant``).

Settings come from the environment (``SENTREL_*``), read when a command runs, never at import.
"""

import asyncio
import json
import os
import secrets
import shlex
import sys
from pathlib import Path
from typing import Annotated

import aiomqtt
import httpx
import typer
import uvicorn
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from sentrel import scenarios, simulator
from sentrel import scheduler as scheduler_process
from sentrel.assistant import eval as assistant_eval
from sentrel.broker.forwarder import run_forwarder
from sentrel.db import engine as db_engine
from sentrel.db.session import system_session
from sentrel.errors import AppError
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors import polarbase as fake_polarbase
from sentrel.fakevendors.data import FakeConfig
from sentrel.identity.models import User
from sentrel.identity.passwords import (
    hash_password,
    is_valid_email,
    normalize_email,
    validate_new_password,
)
from sentrel.logging_json import configure_logging
from sentrel.mcp.stdio import run_stdio
from sentrel.schemas import NAME_MAX_LENGTH, name_adapter
from sentrel.seed import (
    DEFAULT_VENDOR_BASE_URL,
    VENDOR_DEMO,
    SignIn,
    fakevendor_configs,
    seed_demo,
    simulator_config,
)
from sentrel.settings import Settings
from sentrel.vendors import credentials as vendor_credentials

app = typer.Typer(no_args_is_help=True, help="sentrel administration.")
admin_app = typer.Typer(no_args_is_help=True, help="Administer users.")
db_app = typer.Typer(no_args_is_help=True, help="Manage the database schema.")
app.add_typer(admin_app, name="admin")
app.add_typer(db_app, name="db")
scenario_app = typer.Typer(
    no_args_is_help=True, help="Start and list scenarios on a running simulator."
)
app.add_typer(scenario_app, name="scenario")
assistant_app = typer.Typer(
    no_args_is_help=True, help="Check the assistant against the real model (needs a key)."
)
app.add_typer(assistant_app, name="assistant")

CONTROL_TOKEN_ENV = "SENTREL_SIMULATOR_CONTROL_TOKEN"
CONTROL_URL = f"http://{scenarios.DEFAULT_CONTROL_HOST}:{scenarios.DEFAULT_CONTROL_PORT}"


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
    configure_logging(Settings())
    command.upgrade(_alembic_config(), "head")
    typer.echo("Database is at head")


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path``, readable by the owner only where the OS supports it. An
    existing file's permissions are tightened too (``os.open``'s mode applies only on create)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


async def _seed(
    settings: Settings,
    password: str,
    viewer_password: str | None,
    simulator_path: Path | None,
    vendor_base_url: str,
    eastgate: bool = False,
) -> tuple[dict[str, int], list[SignIn], int, list[str], str | None, str | None]:
    db_engine.configure(settings.database_url)
    gateways = 0
    try:
        async with system_session() as session:
            summary = await seed_demo(
                session, password, vendor_base_url, viewer_password, eastgate=eastgate
            )
            if simulator_path is not None:
                config = await simulator_config(session, settings.broker_url)
                gateways = len(config["gateways"])  # type: ignore[arg-type]
                # Written before the commit: a failed write rolls the rotation back.
                _write_private(simulator_path, json.dumps(config, indent=2) + "\n")
    finally:
        await db_engine.dispose_engines()
    return (
        summary.created,
        summary.sign_ins,
        gateways,
        summary.notes,
        summary.service_key,
        summary.mcp_service_key,
    )


def _write_fakevendor_configs(directory: Path, show_secrets: bool, eastgate: bool = False) -> None:
    """Write ``<vendor>.json`` per fake cloud into ``directory`` and print the ``export`` lines
    the server needs, ready to paste into a shell. A secret set in this process's environment
    (``SENTREL_VENDOR_SECRET_<ref>``, what the server resolves) wins; otherwise one already in a
    file there is kept, so lines exported earlier stay valid. Without ``show_secrets`` a line
    reads the secret from its file with ``jq``; with it, the line carries the value."""
    kept: dict[str, str] = {}
    for slug, (ref, _, _) in VENDOR_DEMO.items():
        from_env = vendor_credentials.resolve(ref)
        if from_env is not None:
            kept[slug] = from_env
            continue
        try:
            kept[slug] = FakeConfig.load(directory / f"{slug}.json").secret
        except (OSError, ValidationError):
            kept[slug] = secrets.token_urlsafe(32)
    lines: list[str] = []
    for slug, config in fakevendor_configs(kept, eastgate=eastgate).items():
        _write_private(directory / f"{slug}.json", config.model_dump_json(indent=2) + "\n")
        path = shlex.quote(str(directory / f"{slug}.json"))
        value = shlex.quote(config.secret) if show_secrets else f"$(jq -r .secret {path})"
        lines.append(f"  export SENTREL_VENDOR_SECRET_{VENDOR_DEMO[slug][0]}={value}")
    typer.echo(f"Fake vendor configs written to {directory} (they hold the vendor secrets).")
    typer.echo("Run these in the shell that starts the API:")
    for line in lines:
        typer.echo(line)


def _echo_sign_ins(sign_ins: list[SignIn], viewer_password_set: bool) -> None:
    """Who signs in with which password: only users created now got this run's passwords."""
    groups: dict[str, list[str]] = {}
    for s in sign_ins:
        if not s.created:
            heading = "Already existed, password unchanged:"
        elif s.role == "viewer" and viewer_password_set:
            heading = "Sign in (password from SENTREL_SEED_VIEWER_PASSWORD) as:"
        else:
            heading = "Sign in (password from SENTREL_SEED_PASSWORD) as:"
        groups.setdefault(heading, []).append(s.email)
    for heading, emails in groups.items():
        typer.echo(heading)
        for email in emails:
            typer.echo(f"  {email}")


_KEY_NOT_SHOWN = (
    "Created the demo {what}; its value is printed only in env 'local', not {env!r}. "
    "To use one, sign in as the tenant's admin and create a key with "
    "POST /api/v1/service-principals."
)


@app.command("seed")
def seed(
    simulator_config_path: Annotated[
        Path | None,
        typer.Option(
            "--simulator-config",
            help="Also rotate every demo broker gateway's credentials and write the simulator "
            "config (with the passwords) to this file. Keep it out of version control.",
        ),
    ] = None,
    fakevendor_config_dir: Annotated[
        Path | None,
        typer.Option(
            "--fakevendor-config",
            help="Also write the fake vendor clouds' configs (with their secrets) into this "
            "directory and print the environment lines to set. Keep it out of version control.",
        ),
    ] = None,
    show_secrets: Annotated[
        bool,
        typer.Option(
            "--show-secrets", help="With --fakevendor-config: print the secret values too."
        ),
    ] = False,
    fakevendor_base_url_template: Annotated[
        str,
        typer.Option(
            "--fakevendor-base-url-template",
            help="Base URL of the demo vendor integrations, with {slug} and {port} (compose: "
            "http://fakevendor-{slug}:{port}). An integration still on the default moves to it.",
        ),
    ] = DEFAULT_VENDOR_BASE_URL,
    eastgate: Annotated[
        bool,
        typer.Option(
            "--eastgate",
            envvar="SENTREL_SEED_EASTGATE",
            help="Also add Eastgate, a 270-device warehouse in the first demo tenant, with "
            "presentation declarations on that tenant's device types (for an operations console).",
        ),
    ] = False,
) -> None:
    """Create the demo tenants, sites, zones and users that are missing (safe to re-run).

    Every seeded user gets the password in SENTREL_SEED_PASSWORD, except viewers when
    SENTREL_SEED_VIEWER_PASSWORD is set: they get that one. Existing rows are left alone.
    """
    if show_secrets and fakevendor_config_dir is None:
        raise _fail("--show-secrets needs --fakevendor-config")
    settings = Settings()
    configure_logging(settings)
    # Outside a developer's machine this output lands in logs (`docker compose logs`).
    show_keys = settings.env == "local"
    if show_secrets and not show_keys:
        raise _fail(f"--show-secrets is for env 'local' only, not {settings.env!r}")
    try:
        sample = fakevendor_base_url_template.format(slug="polarbase", port=9101)
    except (KeyError, IndexError, ValueError):
        sample = ""
    if not sample.startswith(("http://", "https://")):
        raise _fail(
            "--fakevendor-base-url-template must be an http(s) URL using only {slug} and {port}"
        )
    password = os.environ.get("SENTREL_SEED_PASSWORD")
    if not password:
        raise _fail("SENTREL_SEED_PASSWORD is required")
    try:
        validate_new_password(password)
    except AppError as exc:
        raise _fail(exc.message) from None
    viewer_password = os.environ.get("SENTREL_SEED_VIEWER_PASSWORD") or None
    if viewer_password is not None:
        try:
            validate_new_password(viewer_password)
        except AppError as exc:
            raise _fail(f"SENTREL_SEED_VIEWER_PASSWORD: {exc.message}") from None
    created, sign_ins, gateways, notes, service_key, mcp_key = asyncio.run(
        _seed(
            settings,
            password,
            viewer_password,
            simulator_config_path,
            fakevendor_base_url_template,
            eastgate,
        )
    )
    typer.echo("Created: " + ", ".join(f"{n} {kind}" for kind, n in created.items()))
    for note in notes:
        typer.echo(f"Note: {note}")
    _echo_sign_ins(sign_ins, viewer_password is not None)
    if simulator_config_path is not None:
        typer.echo(
            f"Rotated broker credentials of {gateways} gateways; simulator config written to "
            f"{simulator_config_path} (it holds their passwords)"
        )
    if service_key is not None and show_keys:
        typer.echo(
            "Demo service key (shown only now); run this in the shell that starts the simulator:"
        )
        typer.echo(f"  export SENTREL_SIMULATOR_SERVICE_KEY={service_key}")
    elif service_key is not None:
        typer.echo(_KEY_NOT_SHOWN.format(what="simulator's service key", env=settings.env))
    if mcp_key is not None and show_keys:
        typer.echo("Demo MCP key (shown only now); run this in the shell that starts the client:")
        typer.echo(f"  export SENTREL_MCP_SERVICE_KEY={mcp_key}")
    elif mcp_key is not None:
        typer.echo(_KEY_NOT_SHOWN.format(what="MCP key", env=settings.env))
    if fakevendor_config_dir is not None:
        _write_fakevendor_configs(fakevendor_config_dir, show_secrets, eastgate)


@app.command("backfill")
def backfill(
    eastgate: Annotated[
        bool, typer.Option("--eastgate", help="Backfill Eastgate's probes and meters.")
    ] = False,
    days: Annotated[int, typer.Option(min=1, max=400, help="Days of hourly history.")] = 400,
) -> None:
    """Write hourly history for Eastgate's probes and meters; rows that exist are kept."""
    from sentrel.backfill import NotSeeded, backfill_eastgate

    if not eastgate:
        raise _fail("say what to backfill: --eastgate")
    settings = Settings()
    configure_logging(settings)
    try:
        written = asyncio.run(backfill_eastgate(days))
    except NotSeeded as exc:
        raise _fail(str(exc)) from None
    typer.echo(f"Backfilled {written} readings over {days} days.")


@app.command("scheduler")
def scheduler(
    once: Annotated[bool, typer.Option(help="Run each job once and exit.")] = False,
    maintenance_interval: Annotated[
        float,
        typer.Option(
            "--maintenance-interval",
            "--interval",
            min=1,
            help="Seconds between partition maintenance runs (--interval is an alias).",
        ),
    ] = scheduler_process.DEFAULT_MAINTENANCE_INTERVAL_S,
    sweep_interval: Annotated[
        float, typer.Option(min=1, help="Seconds between alarm sweeps.")
    ] = scheduler_process.DEFAULT_SWEEP_INTERVAL_S,
    pull_interval: Annotated[
        float, typer.Option(min=1, help="Seconds between vendor pulls.")
    ] = scheduler_process.DEFAULT_PULL_INTERVAL_S,
    tick_interval: Annotated[
        float, typer.Option(min=1, help="Seconds between control schedule ticks.")
    ] = scheduler_process.DEFAULT_TICK_INTERVAL_S,
    events_interval: Annotated[
        float, typer.Option(min=1, help="Seconds between vendor event pulls.")
    ] = scheduler_process.DEFAULT_EVENTS_INTERVAL_S,
) -> None:
    """Call the API's partition maintenance, alarm sweep, vendor pull, control tick and vendor
    event pull now, then each on its interval."""
    settings = Settings()
    configure_logging(settings)
    try:
        ok = asyncio.run(
            scheduler_process.run(
                settings,
                once=once,
                maintenance_interval_s=maintenance_interval,
                sweep_interval_s=sweep_interval,
                pull_interval_s=pull_interval,
                tick_interval_s=tick_interval,
                events_interval_s=events_interval,
            )
        )
    except KeyboardInterrupt:
        return
    if not ok:
        raise typer.Exit(code=1)


@app.command("forwarder")
def forwarder() -> None:
    """Subscribe to the broker's uplink topics and forward each message to the API."""
    settings = Settings()
    configure_logging(settings)
    try:
        asyncio.run(run_forwarder(settings), loop_factory=_selector_loop())
    except KeyboardInterrupt:
        return


def _selector_loop() -> type[asyncio.AbstractEventLoop] | None:
    # aiomqtt needs add_reader, which the default Windows Proactor loop lacks.
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


@app.command("simulate")
def simulate(
    config: Annotated[
        Path, typer.Option(help="Simulator config written by `sentrel seed --simulator-config`.")
    ],
    interval: Annotated[float, typer.Option(min=0.1, help="Seconds between ticks.")] = 5,
    once: Annotated[bool, typer.Option(help="Publish one tick and exit.")] = False,
    excursion: Annotated[
        str | None,
        typer.Option(help="External id of a device to hold at 12.0 C air temperature (an alarm)."),
    ] = None,
    api_url: Annotated[
        str, typer.Option(help="The API, where devices with snapshotEvery mint uploads.")
    ] = "http://localhost:8000",
    service_key: Annotated[
        str | None,
        typer.Option(
            envvar="SENTREL_SIMULATOR_SERVICE_KEY",
            help="A service key with blobs:write; without it snapshots are skipped.",
        ),
    ] = None,
    control_host: Annotated[
        str, typer.Option(help="Address of the scenario control endpoint (not with --once).")
    ] = scenarios.DEFAULT_CONTROL_HOST,
    control_port: Annotated[
        int, typer.Option(min=1, max=65535, help="Port of the scenario control endpoint.")
    ] = scenarios.DEFAULT_CONTROL_PORT,
    control_token: Annotated[
        str | None,
        typer.Option(
            envvar=CONTROL_TOKEN_ENV,
            help="Bearer token the control endpoint requires; required off loopback.",
        ),
    ] = None,
    retry: Annotated[
        bool,
        typer.Option(
            help="Retry a refused first broker connection for up to 2 minutes (backoff 1-10 s)."
        ),
    ] = True,
) -> None:
    """Publish one uplink per simulated device per tick, one MQTT client per gateway, and serve
    the scenario control endpoint (see `sentrel scenario`). A refused first connection is retried
    (unless --no-retry); a link lost after that exits."""
    configure_logging(Settings())
    if not once and not control_token and not scenarios.is_loopback(control_host):
        raise _fail("--control-token is required when --control-host is not a loopback address")
    try:
        loaded = simulator.SimulatorConfig.load(config)
    except OSError as exc:
        raise _fail(f"Cannot read {config}: {exc.strerror}") from None
    except ValidationError:
        raise _fail(f"{config} is not a simulator config") from None
    if excursion is not None and not any(
        d.external_id == excursion for g in loaded.gateways for d in g.devices
    ):
        raise _fail(f"No simulated device with external id {excursion}")
    try:
        book = scenarios.ScenarioBook(loaded)
    except scenarios.ScenarioError as exc:
        raise _fail(f"Bad scenario schedule in {config}: {exc}") from None
    control = None
    if not once:
        try:
            sock = scenarios.bind_control(control_host, control_port)
        except OSError as exc:
            raise _fail(f"Cannot listen on {control_host}:{control_port}: {exc.strerror}") from None
        try:
            control = scenarios.ControlEndpoint(sock, control_token or None)
        except scenarios.ScenarioError as exc:  # the host resolved off loopback
            sock.close()
            raise _fail(f"{exc}: pass --control-token") from None
    try:
        asyncio.run(
            simulator.run(
                loaded,
                interval_s=interval,
                once=once,
                excursion=excursion,
                api_url=api_url,
                service_key=service_key,
                book=book,
                control=control,
                retry=retry,
            ),
            loop_factory=_selector_loop(),
        )
    except KeyboardInterrupt:
        return
    except aiomqtt.MqttError as exc:
        raise _fail(f"Broker error: {exc}") from None
    finally:
        if control is not None:
            control.sock.close()
    if once:
        devices = sum(len(g.devices) for g in loaded.gateways)
        typer.echo(f"Published {devices} uplinks from {len(loaded.gateways)} gateways")


def _control(method: str, url: str, token: str | None, body: object = None) -> dict[str, object]:
    """Call the simulator's control endpoint; a refusal or no answer exits 1 with why."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.request(
            method, f"{url.rstrip('/')}/scenarios", json=body, headers=headers, timeout=10
        )
    except httpx.HTTPError:
        raise _fail(f"No simulator answered at {url} (is `sentrel simulate` running?)") from None
    try:
        doc = response.json()
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise _fail(f"Unexpected answer from {url}: HTTP {response.status_code}")
    if response.status_code == 401:
        raise _fail(f"The simulator refused the control token (set {CONTROL_TOKEN_ENV})")
    if response.is_error:
        error = doc.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        raise _fail(f"Refused: {message or f'HTTP {response.status_code}'}")
    return doc


def _run_line(run: object) -> str:
    if not isinstance(run, dict):
        return str(run)
    return (
        f"{run.get('name')} on {run.get('target')}: {run.get('startedAt')} to {run.get('endsAt')}"
    )


_ControlUrl = Annotated[str, typer.Option(help="The simulator's control endpoint.")]
_ControlToken = Annotated[
    str | None,
    typer.Option(envvar=CONTROL_TOKEN_ENV, help="Bearer token, if the simulator has one."),
]


@scenario_app.command("start")
def scenario_start(
    name: Annotated[str, typer.Argument(help=f"One of {', '.join(scenarios.NAMES)}.")],
    target: Annotated[
        str,
        typer.Option(
            help="A zone id (room-warming), device external id (door-left-open) or gateway id "
            "(gateway-silent)."
        ),
    ],
    minutes: Annotated[int, typer.Option(help="How long the run lasts, 1 to 240.")],
    url: _ControlUrl = CONTROL_URL,
    token: _ControlToken = None,
) -> None:
    """Start a scenario run now on the running simulator."""
    doc = _control("POST", url, token, {"name": name, "target": target, "minutes": minutes})
    typer.echo(f"Started {_run_line(doc.get('run'))}")


@scenario_app.command("list")
def scenario_list(url: _ControlUrl = CONTROL_URL, token: _ControlToken = None) -> None:
    """List the scenario runs active on the running simulator."""
    runs = _control("GET", url, token).get("runs")
    if not isinstance(runs, list) or not runs:
        typer.echo("No active scenarios")
        return
    for run in runs:
        typer.echo(_run_line(run))


@assistant_app.command("smoke")
def assistant_smoke(
    question: Annotated[
        str, typer.Option(help="The question to ask.")
    ] = assistant_eval.SMOKE_QUESTION,
) -> None:
    """Check the Gemini key and model: the models the key can use, the tools and their
    declarations' token cost, and one question (no tool runs) with the calls and the answer."""
    settings = Settings()
    if not settings.gemini_api_key:
        typer.echo("Set SENTREL_GEMINI_API_KEY to run the smoke check", err=True)
        raise typer.Exit(code=2)
    if not asyncio.run(assistant_eval.smoke(settings, question, typer.echo)):
        raise typer.Exit(code=1)


async def _eval(
    api_url: str, email: str, password: str, tenant: str | None, site: str | None
) -> assistant_eval.Report:
    async with httpx.AsyncClient(
        base_url=api_url, timeout=httpx.Timeout(120, connect=10)
    ) as client:
        return await assistant_eval.run_eval(client, email, password, tenant, site, typer.echo)


@assistant_app.command("eval")
def assistant_eval_command(
    email: Annotated[str, typer.Option(help="Sign-in email of a user in tenant A.")],
    password: Annotated[
        str, typer.Option(prompt=True, hide_input=True, help="Prompted for when omitted.")
    ],
    api_url: Annotated[str, typer.Option(help="The running API.")] = "http://localhost:8000",
    tenant: Annotated[
        str | None, typer.Option(help="Tenant slug, for a user in several tenants.")
    ] = None,
    site: Annotated[
        str | None,
        typer.Option(help="Site slug to ask about (default: the one with a warm room)."),
    ] = None,
) -> None:
    """Ask the fixed question set through the running API and score each answer against the
    site status table. Exits 1 below 100 %. Start the scenarios it names first."""
    try:
        report = asyncio.run(_eval(api_url, email, password, tenant, site))
    except assistant_eval.EvalError as exc:
        raise _fail(str(exc)) from None
    except httpx.ConnectError:
        raise _fail(f"No API answered at {api_url}") from None
    except httpx.HTTPError as exc:
        raise _fail(f"The API connection failed: {type(exc).__name__}") from None
    if report.passed < len(report.results):
        raise typer.Exit(code=1)


@app.command("fakevendor")
def fakevendor(
    name: Annotated[str, typer.Argument(help="Which fake vendor cloud: polarbase or chillnet.")],
    config: Annotated[Path, typer.Option(help="Fake vendor config (JSON).")],
    port: Annotated[int, typer.Option(min=1, max=65535, help="Port to listen on.")],
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
) -> None:
    """Serve an invented vendor cloud for exercising the vendor lane."""
    configure_logging(Settings())
    if name not in ("polarbase", "chillnet"):
        raise _fail(f"Unknown fake vendor {name}; use polarbase or chillnet")
    try:
        loaded = FakeConfig.load(config)
    except OSError as exc:
        raise _fail(f"Cannot read {config}: {exc.strerror}") from None
    except ValidationError:
        raise _fail(f"{config} is not a fake vendor config") from None
    served = (
        fake_polarbase.create_app(loaded)
        if name == "polarbase"
        else fake_chillnet.create_app(loaded)
    )
    # Logging is configure_logging's: uvicorn's default config would replace its handlers.
    uvicorn.run(served, host=host, port=port, log_config=None)


@app.command("openapi")
def openapi() -> None:
    """Print the API's OpenAPI document as sorted, indented JSON (the UI's typed contract)."""
    from sentrel.main import create_app

    typer.echo(json.dumps(create_app().openapi(), indent=2, sort_keys=True))


@app.command("mcp")
def mcp(
    service_key: Annotated[
        str | None,
        typer.Option(
            envvar="SENTREL_MCP_SERVICE_KEY",
            help="A service key holding mcp:use; the session acts as that key.",
        ),
    ] = None,
) -> None:
    """Serve the MCP tools over stdio (stdout is the protocol; logs go to stderr)."""
    if not service_key:
        typer.echo("A service key is required: --service-key or SENTREL_MCP_SERVICE_KEY", err=True)
        raise typer.Exit(code=2)
    settings = Settings()
    configure_logging(settings)  # stderr only: stdout is the protocol
    try:
        served = asyncio.run(run_stdio(settings, service_key))
    except KeyboardInterrupt:
        return
    if not served:
        typer.echo("The service key is not valid or does not hold mcp:use", err=True)
        raise typer.Exit(code=2)
