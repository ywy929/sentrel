"""Logs: one JSON object per line outside local/test, the request id on every line of a
request, the caller in the access line, and every long-running process configured alike."""

import json
import logging
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import Depends, FastAPI
from starlette.types import ASGIApp
from typer.testing import CliRunner as TyperRunner

from sentrel import cli, simulator
from sentrel import scheduler as scheduler_process
from sentrel.logging_json import (
    HANDLER_NAME,
    JsonFormatter,
    configure_logging,
    note_principal,
    request_context,
)
from sentrel.settings import Settings
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user


def _record(
    msg: str = "hello %s",
    args: tuple[Any, ...] = ("world",),
    *,
    extra: dict[str, Any] | None = None,
    exc_info: Any = None,
) -> logging.LogRecord:
    return logging.getLogger("sentrel.sample").makeRecord(
        "sentrel.sample", logging.WARNING, __file__, 1, msg, args, exc_info, extra=extra
    )


def _line(record: logging.LogRecord) -> dict[str, Any]:
    out = JsonFormatter().format(record)
    assert "\n" not in out
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return parsed


class _Lines(logging.Handler):
    """Formats each record with the JSON formatter as it is emitted (the request is live)."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def lines() -> Iterator[_Lines]:
    handler = _Lines()
    log = logging.getLogger("sentrel")
    log.addHandler(handler)
    yield handler
    log.removeHandler(handler)


@pytest.fixture
def restore_logging() -> Iterator[None]:
    yield
    configure_logging(Settings(_env_file=None))  # back to text, as the suite runs


def test_json_line_shape_and_request_id() -> None:
    plain = _line(_record())
    assert set(plain) == {"timestamp", "severity", "logger", "message"}
    assert plain["severity"] == "WARNING"
    assert plain["logger"] == "sentrel.sample"
    assert plain["message"] == "hello world"
    assert plain["timestamp"].endswith("+00:00")

    with request_context("req-abc"):
        inside = _line(_record(extra={"device": "fridge-1", "count": 3}))
    assert inside["request_id"] == "req-abc"
    assert (inside["device"], inside["count"]) == ("fridge-1", 3)
    assert "request_id" not in _line(_record())  # unbound again after the block


def test_colliding_extra_renamed() -> None:
    clashing = {k: f"x-{k}" for k in ("timestamp", "severity", "logger", "request_id")}
    record = _record(extra={**clashing, "exception": "x-exception"})
    record.__dict__["message"] = "x-message"  # what extra={"message": ...} would have meant
    with request_context("real-id"):
        line = _line(record)
    assert line["severity"] == "WARNING"
    assert line["logger"] == "sentrel.sample"
    assert line["message"] == "hello world"
    assert line["request_id"] == "real-id"
    assert "exception" not in line
    for key in (*clashing, "exception", "message"):
        assert line[f"extra_{key}"] == f"x-{key}"


def test_renamed_extra_never_overwrites_a_real_one() -> None:
    record = _record(
        extra={"timestamp": "a", "extra_timestamp": "b", "extra_timestamp_2": "c", "x": 1}
    )
    line = _line(record)
    assert line["extra_timestamp"] == "b"
    assert line["extra_timestamp_2"] == "c"
    assert line["extra_timestamp_3"] == "a"
    assert line["x"] == 1


def test_non_finite_numbers_stay_valid_json() -> None:
    out = JsonFormatter().format(
        _record(extra={"nan": float("nan"), "inf": float("inf"), "deep": [{"v": -float("inf")}]})
    )
    line = json.loads(out, parse_constant=lambda c: pytest.fail(f"invalid JSON constant {c}"))
    assert (line["nan"], line["inf"], line["deep"]) == (None, None, [{"v": None}])
    assert line["message"] == "hello world"


def test_stack_info_field() -> None:
    record = _record()
    record.stack_info = "Stack (most recent call last):\n  File x"
    line = _line(record)
    assert line["stack_info"].startswith("Stack (most recent call last):")
    assert "stack_info" not in _line(_record())


def test_unserialisable_extra_stringified() -> None:
    class Thing:
        def __str__(self) -> str:
            return "a thing"

    line = _line(
        _record(extra={"thing": Thing(), "path": Path("/tmp/x"), "nested": {"t": Thing()}})
    )
    assert line["thing"] == "a thing"
    assert line["path"] == "/tmp/x"
    assert line["nested"] == {"t": "a thing"}


def test_exception_field() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        line = _line(_record(exc_info=sys.exc_info()))
    assert line["exception"].startswith("Traceback")
    assert "ValueError: boom" in line["exception"]
    assert line["message"] == "hello world"


def test_formatter_never_raises() -> None:
    class Hostile:
        def __str__(self) -> str:
            raise RuntimeError("no str")

        def __repr__(self) -> str:
            raise RuntimeError("no repr")

    loop: dict[str, Any] = {}
    loop["self"] = loop
    records = [
        _record(extra={"hostile": Hostile()}),
        _record(extra={"loop": loop}),
        _record(extra={"keys": {(1, 2): "tuple key"}}),
        _record("%d apples", ("not a number",)),
        _record("%s", (Hostile(),)),
    ]
    formatter = JsonFormatter()
    for record in records:
        out = formatter.format(record)
        assert isinstance(out, str) and out
        assert "\n" not in out
        assert "sentrel.sample" in out


def test_text_format_in_local(
    test_settings: Settings, capsys: pytest.CaptureFixture[str], restore_logging: None
) -> None:
    log = logging.getLogger("sentrel.sample")
    configure_logging(Settings(_env_file=None))  # env local
    configure_logging(test_settings)  # env test; idempotent: still one handler
    sentrel = logging.getLogger("sentrel")
    assert [h.get_name() for h in sentrel.handlers].count(HANDLER_NAME) == 1
    log.warning("plain %s", "text")
    err = capsys.readouterr().err
    assert "WARNING sentrel.sample plain text" in err
    assert not err.lstrip().startswith("{")

    configure_logging(test_settings.model_copy(update={"env": "public"}))
    assert [h.get_name() for h in sentrel.handlers].count(HANDLER_NAME) == 1
    log.warning("now %s", "json")
    [line] = capsys.readouterr().err.strip().splitlines()
    assert json.loads(line)["message"] == "now json"

    configure_logging(test_settings.model_copy(update={"env": "public", "log_format": "text"}))
    log.warning("forced text")
    assert "WARNING sentrel.sample forced text" in capsys.readouterr().err

    configure_logging(test_settings.model_copy(update={"log_format": "json"}))
    log.warning("forced json")
    assert json.loads(capsys.readouterr().err)["message"] == "forced json"


def test_log_format_setting_accepts_only_text_or_json() -> None:
    assert Settings(_env_file=None).log_format is None
    assert Settings(_env_file=None, log_format="json").log_format == "json"
    with pytest.raises(ValueError):
        Settings(_env_file=None, log_format="yaml")  # type: ignore[arg-type]


async def _no_op(*_: Any, **__: Any) -> bool:
    return True


def test_cli_processes_use_configure_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every long-running process configures logging once, before it starts serving."""
    calls: list[object] = []
    monkeypatch.setattr(cli, "configure_logging", calls.append)
    monkeypatch.setattr(cli, "run_forwarder", _no_op)
    monkeypatch.setattr(cli, "run_stdio", _no_op)
    monkeypatch.setattr(scheduler_process, "run", _no_op)
    monkeypatch.setattr(simulator, "run", _no_op)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_, **__: None)
    sim = tmp_path / "sim.json"
    sim.write_text(json.dumps({"brokerUrl": "mqtt://localhost:1883", "gateways": []}))
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps({"secret": "made-up", "devices": []}))
    commands = {
        "forwarder": ["forwarder"],
        "scheduler": ["scheduler", "--once"],
        "simulate": ["simulate", "--config", str(sim), "--once"],
        "fakevendor": ["fakevendor", "chillnet", "--config", str(fake), "--port", "9"],
        "mcp": ["mcp", "--service-key", "sk_made_up"],
    }
    for name, args in commands.items():
        calls.clear()
        result = TyperRunner().invoke(cli.app, args)
        assert result.exit_code == 0, (name, result.output)
        assert len(calls) == 1, name
        assert isinstance(calls[0], Settings), name


def test_configure_logging_on_a_fresh_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in a new process: no handler yet and propagating (conftest's guard undone)."""
    tree = logging.getLogger("sentrel")
    monkeypatch.setattr(tree, "handlers", [])
    monkeypatch.setattr(tree, "propagate", True)
    configure_logging(Settings(_env_file=None))
    configure_logging(Settings(_env_file=None))
    assert tree.propagate is False
    assert len(tree.handlers) == 1
    assert tree.handlers[0].get_name() == HANDLER_NAME


async def test_principal_noted_in_a_thread_run_dependency_reaches_the_access_line(
    app: ASGIApp, client: httpx.AsyncClient, lines: _Lines
) -> None:
    """A sync dependency runs in a worker thread on a copy of the context; the access line
    still names the principal it noted."""
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    loop_thread = threading.get_ident()
    threads: list[int] = []

    def sync_caller() -> None:
        threads.append(threading.get_ident())
        note_principal("service", "made-up-id")

    @inner.get("/_test/sync-principal")
    def _sync_route(_: None = Depends(sync_caller)) -> dict[str, bool]:
        return {"ok": True}

    r = await client.get("/_test/sync-principal")
    assert r.status_code == 200
    assert threads and threads[0] != loop_thread
    [access] = [line for line in lines.lines if line["logger"] == "sentrel.access"]
    assert access["principal"] == "service:made-up-id"


async def test_500_carries_request_id_and_access_line(
    app: object, client: httpx.AsyncClient, lines: _Lines
) -> None:
    r = await client.get("/_test/boom", headers={"X-Request-ID": "boom-7"})
    assert r.status_code == 500
    assert r.headers["x-request-id"] == "boom-7"
    access = [line for line in lines.lines if line["logger"] == "sentrel.access"]
    assert len(access) == 1
    assert access[0]["request_id"] == "boom-7"
    assert (access[0]["method"], access[0]["path"], access[0]["status"]) == (
        "GET",
        "/_test/boom",
        500,
    )
    [error] = [line for line in lines.lines if line["logger"] == "sentrel.error"]
    assert error["request_id"] == "boom-7"
    assert "secret internal detail" in error["exception"]


async def test_access_line_names_principal(client: httpx.AsyncClient, lines: _Lines) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    service, key = await make_service_key(tenant, ("hierarchy:read",))

    await client.get("/healthz")
    await client.get("/api/v1/sites", headers=auth_headers(user, tenant))
    await client.get("/api/v1/sites", headers={"Authorization": f"Bearer {key}"})
    await client.get("/api/v1/sites", headers={"Authorization": "Bearer nope"})

    access = [line for line in lines.lines if line["logger"] == "sentrel.access"]
    assert [line["principal"] for line in access] == [
        "-",
        f"user:{user.id}",
        f"service:{service.id}",
        "-",
    ]
    assert [line["status"] for line in access] == [200, 200, 200, 401]
    assert f"principal=user:{user.id}" in access[1]["message"]
    assert "principal=-" in access[0]["message"]
