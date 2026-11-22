import os
import subprocess
import sys

import httpx
import pytest
from pydantic import ValidationError

from sentrel.main import create_asgi_app
from sentrel.settings import DEV_JWT_SECRET, Settings


async def test_healthz(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_unknown_route_uses_error_envelope(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


async def test_validation_error_uses_error_envelope(app: object, client: httpx.AsyncClient) -> None:
    r = await client.get("/_test/int?n=abc")
    assert r.status_code == 422
    body = r.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"] is not None


async def test_unhandled_exception_is_500_envelope_without_detail(
    app: object, client: httpx.AsyncClient
) -> None:
    r = await client.get("/_test/boom")
    assert r.status_code == 500
    assert r.json() == {
        "error": {"code": "internal_error", "message": "Internal error", "details": None}
    }


async def test_wrong_method_uses_error_envelope(client: httpx.AsyncClient) -> None:
    r = await client.post("/healthz")
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "method_not_allowed"


async def test_every_response_carries_a_request_id_even_a_500(
    app: object, client: httpx.AsyncClient
) -> None:
    for path in ("/healthz", "/api/v1/nope", "/_test/boom"):
        assert (await client.get(path)).headers["x-request-id"]


async def test_incoming_request_id_is_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"


async def test_access_log_does_not_record_blob_token() -> None:
    import logging

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    capture = Capture()
    log = logging.getLogger("sentrel.access")
    app = create_asgi_app()  # configures the access logger
    log.addHandler(capture)
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            await c.get("/blobs/SECRET-TOKEN.abc")
            await c.get("/healthz")
    finally:
        log.removeHandler(capture)
    assert any("/blobs/<token>" in m for m in records), records
    assert not any("SECRET-TOKEN" in m for m in records), records
    assert any("/healthz" in m for m in records)


async def test_create_asgi_app_serves_healthz() -> None:
    transport = httpx.ASGITransport(app=create_asgi_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/healthz")
    assert r.json() == {"status": "ok"} and r.headers["x-request-id"]


def test_importing_app_needs_no_environment() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SENTREL_")}
    result = subprocess.run(
        [sys.executable, "-c", "import sentrel.main, sentrel.db.deps, sentrel.tenancy.models"],
        env=env,
        cwd=os.path.dirname(__file__),  # no .env file in tests/
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# Valid outside local except for what a test overrides, so only the field under test is weak.
_OUTSIDE_LOCAL: dict[str, object] = {
    "env": "prod",
    "jwt_secret": "j" * 40,
    "forwarder_secret": "f" * 40,
    "broker_auth_secret": "b" * 40,
    "scheduler_secret": "s" * 40,
    "commander_secret": "c" * 40,
    "blob_signing_secret": "l" * 40,
    "blob_store": "s3",
    "blob_bucket": "bkt",
}


def _outside_local(**overrides: object) -> Settings:
    return Settings(_env_file=None, **(_OUTSIDE_LOCAL | overrides))  # type: ignore[arg-type]


def test_outside_local_baseline_is_accepted() -> None:
    assert _outside_local().env == "prod"


@pytest.mark.parametrize("secret", ["", "short", " " * 40, DEV_JWT_SECRET])
def test_settings_refuse_weak_secret_outside_local(secret: str) -> None:
    with pytest.raises(ValidationError, match="jwt_secret"):
        _outside_local(jwt_secret=secret)
    assert Settings(_env_file=None, env="local", jwt_secret=secret).env == "local"


def test_settings_refuse_default_secret_outside_local() -> None:
    values = {k: v for k, v in _OUTSIDE_LOCAL.items() if k != "jwt_secret"}
    with pytest.raises(ValidationError, match="jwt_secret"):
        Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_settings_refuse_a_grant_shorter_than_a_question() -> None:
    # The question's 90 s deadline plus session setup must fit inside one grant.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, assistant_grant_seconds=119)
    assert Settings(_env_file=None, assistant_grant_seconds=120).assistant_grant_seconds == 120


async def test_readyz_ok_when_database_answers(client: httpx.AsyncClient) -> None:
    r = await client.get("/readyz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_readyz_503_when_database_unreachable(test_settings: Settings) -> None:
    from sentrel.db import engine as db_engine

    unreachable = test_settings.model_copy(
        update={"database_url": "postgresql+asyncpg://sentrel_app:x@127.0.0.1:1/sentrel"}
    )
    transport = httpx.ASGITransport(app=create_asgi_app(unreachable), raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/readyz")
    finally:
        await db_engine.dispose_engines()
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "not_ready"


def test_create_asgi_app_configures_the_sentrel_logger_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    tree = logging.getLogger("sentrel")
    # A fresh tree, as in a new process: no handler, propagating (undoing conftest's guard).
    monkeypatch.setattr(tree, "handlers", [])
    monkeypatch.setattr(tree, "propagate", True)
    create_asgi_app()
    create_asgi_app()
    assert len(tree.handlers) == 1
    assert tree.propagate is False
    for name in ("sentrel.access", "sentrel.error", "sentrel.mcp", "sentrel.assistant"):
        log = logging.getLogger(name)
        assert log.handlers == []  # the tree's one handler serves them all
        assert log.getEffectiveLevel() <= logging.INFO
        assert log.propagate is True


async def test_request_produces_one_access_record() -> None:
    import logging

    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    app = create_asgi_app()
    log = logging.getLogger("sentrel.access")
    capture = Capture()
    log.addHandler(capture)
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            await c.get("/healthz")
    finally:
        log.removeHandler(capture)
    assert len(records) == 1
    assert "/healthz" in records[0].getMessage()


async def test_validation_error_does_not_echo_input(client: httpx.AsyncClient) -> None:
    r = await client.post("/api/v1/auth/login", json={"password": "s3cret-value-xyz"})
    assert r.status_code == 422
    assert "s3cret-value-xyz" not in r.text
    assert r.json()["error"]["code"] == "validation_error"
