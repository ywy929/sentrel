"""The streaming assistant route, driven by a scripted model over the app's own MCP tools."""

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp, Message

from sentrel import ratelimit
from sentrel.assistant import routes as routes_module
from sentrel.assistant.model import (
    FakeFactory,
    FakeItem,
    FakeModel,
    ModelBusy,
    TextPiece,
    ToolCall,
    ToolCalls,
    Usage,
    fake_factory,
)
from sentrel.db.session import tenant_session
from sentrel.identity.models import User
from sentrel.identity.principal import ROLE_SCOPES
from sentrel.main import create_asgi_app
from sentrel.mcp.grant import decode_grant
from sentrel.mcp.tools.hierarchy import NOT_FOUND
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

ASK = "/api/v1/assistant/ask"
QUESTION = {"messages": [{"role": "user", "text": "how are my sites?"}]}


class _Body(httpx.AsyncByteStream):
    """The response body as the app sends it; closing it is the client disconnecting."""

    def __init__(
        self, chunks: asyncio.Queue[bytes | None], gone: asyncio.Event, task: asyncio.Task[None]
    ) -> None:
        self._chunks, self._gone, self._task = chunks, gone, task

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (chunk := await self._chunks.get()) is not None:
            yield chunk

    async def aclose(self) -> None:
        self._gone.set()
        await self._task


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """Like httpx's ASGITransport, but hands body chunks over as they are sent.

    httpx's own transport buffers the whole body, so it cannot show the first event arriving
    early, nor a client leaving mid-stream. Spec version 2.3, as uvicorn's HTTP protocols
    declare, so Starlette listens for the disconnect.

    With ``stall=True`` the reader goes slow after the first chunk: every later body send
    blocks, as a server's send does while its socket's write buffer is full.
    """

    def __init__(self, app: ASGIApp, stall: bool = False) -> None:
        self.app = app
        self.stall = stall

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = b"".join([part async for part in request.stream])  # type: ignore[union-attr]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.host, request.url.port or 80),
            "client": ("127.0.0.1", 50000),
            "root_path": "",
        }
        chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        started, gone = asyncio.Event(), asyncio.Event()
        start: dict[str, Any] = {}
        delivered = False

        async def receive() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                start.update(message)
                started.set()
            elif message["type"] == "http.response.body":
                if self.stall and not chunks.empty():
                    await asyncio.Event().wait()
                if message.get("body"):
                    chunks.put_nowait(message["body"])
                if not message.get("more_body", False):
                    chunks.put_nowait(None)

        async def run() -> None:
            try:
                await self.app(scope, receive, send)  # type: ignore[arg-type]
            finally:
                chunks.put_nowait(None)

        task = asyncio.create_task(run())
        waiter = asyncio.create_task(started.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not started.is_set():
            waiter.cancel()
            await task
            raise AssertionError("the app finished without starting a response")
        return httpx.Response(
            start["status"], headers=start.get("headers", []), stream=_Body(chunks, gone, task)
        )


def _inner(asgi_app: ASGIApp) -> FastAPI:
    inner = asgi_app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    return inner


def _inject(asgi_app: ASGIApp, turns: list[list[FakeItem]]) -> tuple[FakeModel, FakeFactory]:
    fake = FakeModel(turns)
    factory = fake_factory(fake)
    _inner(asgi_app).state.model_factory = factory
    return fake, factory


@asynccontextmanager
async def _client(
    asgi_app: ASGIApp, headers: dict[str, str], stall: bool = False
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(asgi_app, stall), base_url="http://test", headers=headers
    ) as client:
        yield client


async def _events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            yield json.loads(line[len("data: ") :])


async def _ask(
    asgi_app: ASGIApp, headers: dict[str, str], body: dict[str, Any] = QUESTION
) -> list[dict[str, Any]]:
    async with _client(asgi_app, headers) as client, client.stream("POST", ASK, json=body) as r:
        assert r.status_code == 200, await r.aread()
        return [event async for event in _events(r)]


@dataclass
class Asker:
    tenant: Tenant
    user: User
    headers: dict[str, str] = field(default_factory=dict)


async def _asker(slug: str = "acme", role: str = "viewer") -> Asker:
    tenant = await make_tenant(slug)
    await make_site(tenant, "depot-north", "Depot North")
    user = await make_user(f"{role}@{slug}.example", tenant=tenant, role=role)
    return Asker(tenant, user, auth_headers(user, tenant))


@pytest.fixture
def assistant_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """sentrel.assistant at INFO; caplog sees the sentrel tree (conftest)."""
    caplog.set_level(logging.INFO, logger="sentrel.assistant")
    yield caplog


def _question_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "sentrel.assistant" and r.getMessage().startswith("assistant question ")
    ]


LINE = re.compile(
    r"^assistant question principal=(?P<principal>\S+) tenant=(?P<tenant>\S+) "
    r"tools=(?P<tools>\S*) calls=(?P<calls>\d+) input_tokens=(?P<input>\d+) "
    r"output_tokens=(?P<output>\d+) outcome=(?P<outcome>\S+) ms=\d+$"
)


async def _assistant_count(owner_conn: AsyncConnection, asker: Asker) -> int:
    total = await owner_conn.scalar(
        text(
            "select coalesce(sum(count), 0) from rate_counters "
            "where principal_id = :p and purpose = 'assistant'"
        ),
        {"p": asker.user.id},
    )
    return int(total)


def _no_producer_left() -> bool:
    return not [
        t
        for t in asyncio.all_tasks()
        if t.get_name() == routes_module.PRODUCER_NAME and not t.done()
    ]


# --- the stream -----------------------------------------------------------------------------


async def test_streams_tool_and_text_events_then_done(door: ASGIApp) -> None:
    asker = await _asker()
    _, factory = _inject(
        door,
        [
            [ToolCalls([ToolCall("c1", "list_sites", {})]), Usage(10, 2)],
            [TextPiece("Depot North "), TextPiece("is fine."), Usage(30, 5)],
        ],
    )
    events = await _ask(door, asker.headers)
    assert [e["type"] for e in events] == ["tool_start", "tool_end", "text", "text", "done"]
    assert events[0] == {"type": "tool_start", "id": "c1", "name": "list_sites", "arguments": {}}
    assert events[1]["id"] == "c1" and events[1]["isError"] is False
    assert "Depot North" in events[1]["text"]
    assert events[-1] == {"type": "done", "inputTokens": 40, "outputTokens": 7, "toolCalls": 1}
    # The model saw the thread as sent, and every tool the viewer's grant reaches.
    _, tools, thread = factory.calls[0]
    assert [(m.role, m.text) for m in thread] == [("user", "how are my sites?")]
    assert "list_alarms" in {tool.name for tool in tools}


async def test_first_event_arrives_before_answer_finishes(door: ASGIApp) -> None:
    asker = await _asker()
    gate = asyncio.Event()
    _inject(door, [[TextPiece("Looking"), gate, TextPiece(" done."), Usage(1, 1)]])
    async with (
        _client(door, asker.headers) as client,
        client.stream("POST", ASK, json=QUESTION) as response,
    ):
        events = _events(response)
        async with asyncio.timeout(10):
            first = await anext(events)
        assert first == {"type": "text", "delta": "Looking"}
        assert not gate.is_set()
        gate.set()
        rest = [event async for event in events]
    assert [e["type"] for e in rest] == ["text", "done"]


async def test_headers_no_cache_no_buffer(door: ASGIApp) -> None:
    asker = await _asker()
    _inject(door, [[TextPiece("ok"), Usage(1, 1)]])
    async with (
        _client(door, asker.headers) as client,
        client.stream("POST", ASK, json=QUESTION) as response,
    ):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        body = (await response.aread()).decode()
    # Each event is one data line and a blank line.
    assert body == 'data: {"type":"text","delta":"ok"}\n\n' + (
        'data: {"type":"done","inputTokens":1,"outputTokens":1,"toolCalls":0}\n\n'
    )


async def test_timeout_error_event(door: ASGIApp, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes_module, "QUESTION_TIMEOUT_S", 0.3)
    asker = await _asker()
    _inject(door, [[TextPiece("Thinking"), asyncio.Event()]])
    async with asyncio.timeout(10):
        events = await _ask(door, asker.headers)
    assert events == [
        {"type": "text", "delta": "Thinking"},
        {
            "type": "error",
            "kind": "timeout",
            "message": "That took too long; ask something narrower.",
            "retryAfter": None,
        },
    ]
    assert _no_producer_left()


async def test_model_exception_failed_event_and_logged(
    door: ASGIApp, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()
    _inject(door, [[RuntimeError("secret internal detail")]])
    events = await _ask(door, asker.headers)
    assert len(events) == 1
    error = events[0]
    assert error["type"] == "error" and error["kind"] == "failed"
    assert "secret" not in error["message"] and error["retryAfter"] is None
    traced = [r for r in assistant_log.records if r.exc_info is not None]
    assert len(traced) == 1 and traced[0].levelno == logging.ERROR
    assert traced[0].exc_info is not None
    assert "secret internal detail" in logging.Formatter().formatException(traced[0].exc_info)
    [line] = _question_lines(assistant_log)
    assert "outcome=failed" in line


async def test_lost_mcp_session_failed_event_without_internals(
    door: ASGIApp, owner_conn: AsyncConnection, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()
    # The MCP door's own limit is full for this user: the session is refused (429) and lost.
    await owner_conn.execute(
        text(
            "insert into rate_counters (tenant_id, principal_id, purpose, minute, count) "
            "select :t, :p, 'mcp', date_trunc('minute', now()) + m * interval '1 minute', 120 "
            "from generate_series(0, 1) m"
        ),
        {"t": asker.tenant.id, "p": asker.user.id},
    )
    _, factory = _inject(door, [[TextPiece("never")]])
    events = await _ask(door, asker.headers)
    assert events == [
        {
            "type": "error",
            "kind": "failed",
            "message": "The assistant lost access to its tools; try again.",
            "retryAfter": None,
        }
    ]
    assert factory.calls == []
    [traced] = [r for r in assistant_log.records if r.exc_info is not None]
    assert traced.exc_info is not None
    assert isinstance(traced.exc_info[1], routes_module.McpSessionLost)
    [line] = _question_lines(assistant_log)
    assert "outcome=failed" in line


async def test_model_busy_question_still_counted(
    door: ASGIApp, owner_conn: AsyncConnection, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()
    _inject(door, [[ToolCalls([ToolCall("c1", "list_sites", {})]), Usage(5, 1)], [ModelBusy(17)]])
    events = await _ask(door, asker.headers)
    assert [e["type"] for e in events] == ["tool_start", "tool_end", "error"]
    assert events[-1] == {
        "type": "error",
        "kind": "model_busy",
        "message": "The model is busy; try again shortly.",
        "retryAfter": 17,
    }
    assert await _assistant_count(owner_conn, asker) == 1
    [line] = _question_lines(assistant_log)
    match = LINE.match(line)
    assert match is not None
    assert match["outcome"] == "model_busy" and match["calls"] == "1"
    assert match["tools"] == "list_sites" and match["input"] == "5"


class _Watch:
    """Records the fake model being cancelled and the MCP session opening and closing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.seen: list[str] = []
        real_open = routes_module.open_tools

        @asynccontextmanager
        async def watched_open(*args: Any) -> AsyncIterator[Any]:
            self.seen.append("opened")
            try:
                async with real_open(*args) as tools:
                    yield tools
            finally:
                self.seen.append("closed")

        monkeypatch.setattr(routes_module, "open_tools", watched_open)

    def blocker(self, linger: float = 0.0) -> asyncio.Event:
        """An item that blocks the model's turn until cancelled, then spends ``linger`` s
        cleaning up, as a session stuck closing would."""
        seen = self.seen

        class Blocker(asyncio.Event):
            async def wait(self) -> bool:
                try:
                    return await super().wait()
                except asyncio.CancelledError:
                    seen.append("cancelled")
                    await asyncio.sleep(linger)
                    raise

        return Blocker()


async def test_disconnect_cancels_producer_and_closes_session(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()
    watch = _Watch(monkeypatch)
    _inject(door, [[TextPiece("Partial"), watch.blocker(), TextPiece(" never sent")]])
    async with asyncio.timeout(10), _client(door, asker.headers) as client:
        async with client.stream("POST", ASK, json=QUESTION) as response:
            first = await anext(_events(response))
            assert first == {"type": "text", "delta": "Partial"}
        # Leaving the block closed the response: the client is gone.
    assert watch.seen == ["opened", "cancelled", "closed"]
    assert _no_producer_left()
    [line] = _question_lines(assistant_log)
    assert "outcome=cancelled" in line


async def test_disconnect_during_a_stalled_send_still_cleans_up(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, assistant_log: pytest.LogCaptureFixture
) -> None:
    """The client leaves while the server is blocked sending to it, not waiting on the queue:
    the body iterator sits suspended at its ``yield`` and must still be closed at once."""
    asker = await _asker()
    watch = _Watch(monkeypatch)
    _inject(door, [[TextPiece("Partial"), TextPiece(" stuck in send"), watch.blocker()]])
    async with asyncio.timeout(10), _client(door, asker.headers, stall=True) as client:
        async with client.stream("POST", ASK, json=QUESTION) as response:
            first = await anext(_events(response))
            assert first == {"type": "text", "delta": "Partial"}
            # Let the producer reach the blocker and the server block in its second send.
            await asyncio.sleep(0.2)
    assert watch.seen == ["opened", "cancelled", "closed"]
    assert _no_producer_left()
    [line] = _question_lines(assistant_log)
    assert "outcome=cancelled" in line


async def test_stuck_producer_cleanup_is_bounded_and_logged(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, assistant_log: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(routes_module, "CLEANUP_TIMEOUT_S", 0.1)
    asker = await _asker()
    watch = _Watch(monkeypatch)
    _inject(door, [[TextPiece("Partial"), watch.blocker(linger=1.0)]])
    started = asyncio.get_running_loop().time()
    async with asyncio.timeout(10), _client(door, asker.headers) as client:
        async with client.stream("POST", ASK, json=QUESTION) as response:
            await anext(_events(response))
    assert asyncio.get_running_loop().time() - started < 0.9
    stuck = [r for r in assistant_log.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in stuck] == ["assistant producer did not stop within 0.1 s"]
    # It does stop, later; let it finish before the test ends.
    [producer] = [t for t in asyncio.all_tasks() if t.get_name() == routes_module.PRODUCER_NAME]
    async with asyncio.timeout(5):
        await asyncio.gather(producer, return_exceptions=True)
    assert watch.seen == ["opened", "cancelled", "closed"]


async def test_other_timeouts_are_failed_not_the_deadline(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()

    @asynccontextmanager
    async def unreachable(*args: Any) -> AsyncIterator[Any]:
        raise TimeoutError("connect timed out")
        yield  # pragma: no cover

    monkeypatch.setattr(routes_module, "open_tools", unreachable)
    _inject(door, [[TextPiece("never")]])
    events = await _ask(door, asker.headers)
    assert events == [
        {
            "type": "error",
            "kind": "failed",
            "message": "Something went wrong while answering; try again.",
            "retryAfter": None,
        }
    ]
    [traced] = [r for r in assistant_log.records if r.exc_info is not None]
    assert traced.exc_info is not None and isinstance(traced.exc_info[1], TimeoutError)
    [line] = _question_lines(assistant_log)
    assert "outcome=failed" in line


async def test_producer_dying_of_a_base_exception_still_ends_with_failed(
    door: ASGIApp, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()

    class Stray(asyncio.Event):
        async def wait(self) -> bool:
            raise asyncio.CancelledError("from a library's own cancel scope")

    _inject(door, [[TextPiece("Partial"), Stray()]])
    async with asyncio.timeout(10):
        events = await _ask(door, asker.headers)
    assert events == [
        {"type": "text", "delta": "Partial"},
        {
            "type": "error",
            "kind": "failed",
            "message": "Something went wrong while answering; try again.",
            "retryAfter": None,
        },
    ]
    assert _no_producer_left()
    [line] = _question_lines(assistant_log)
    assert "outcome=failed" in line
    assert any(r.levelno == logging.ERROR for r in assistant_log.records)


async def test_platform_admin_acting_in_a_tenant_gets_that_tenants_read_grant(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, assistant_log: pytest.LogCaptureFixture
) -> None:
    acme = await make_tenant("acme")
    await make_site(acme, "depot-north", "Depot North")
    borealis = await make_tenant("borealis", "Borealis")
    await make_site(borealis, "borealis-yard", "Borealis Yard")
    root = await make_user("root@platform.example", platform_admin=True)
    grants: list[str] = []
    real_issue = routes_module.issue_grant

    def recording_issue(*args: Any) -> str:
        grants.append(real_issue(*args))
        return grants[-1]

    monkeypatch.setattr(routes_module, "issue_grant", recording_issue)
    _inject(
        door,
        [
            [ToolCalls([ToolCall("c1", "list_sites", {})])],
            [TextPiece("One site."), Usage(1, 1)],
        ],
    )
    headers = {**auth_headers(root), "X-Sentrel-Tenant": "acme"}
    events = await _ask(door, headers)
    [end] = [e for e in events if e["type"] == "tool_end"]
    assert "Depot North" in end["text"] and "Borealis" not in end["text"]
    [grant] = grants
    claims = decode_grant(grant, _inner(door).state.settings)
    assert claims is not None
    assert (claims.id, claims.tenant_id) == (root.id, acme.id)
    # The read scopes and the door's own: never tenants:manage or any write scope.
    assert claims.scopes == {"alarms:read", "hierarchy:read", "telemetry:read", "mcp:use"}
    assert claims.platform_admin is False
    [line] = _question_lines(assistant_log)
    assert f"tenant={acme.id} " in line


async def test_ask_never_returns_its_mcp_grant(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grant opens /mcp on the caller's behalf; a visitor must never get to hold one."""
    asker = await _asker()
    grants: list[str] = []
    real_issue = routes_module.issue_grant

    def recording_issue(*args: Any) -> str:
        grants.append(real_issue(*args))
        return grants[-1]

    monkeypatch.setattr(routes_module, "issue_grant", recording_issue)
    _inject(
        door,
        [
            [ToolCalls([ToolCall("c1", "list_sites", {})]), Usage(1, 1)],
            [TextPiece("Depot North is fine."), Usage(1, 1)],
        ],
    )
    async with (
        _client(door, asker.headers) as client,
        client.stream("POST", ASK, json=QUESTION) as response,
    ):
        assert response.status_code == 200
        headers = "\n".join(f"{k}: {v}" for k, v in response.headers.multi_items())
        body = (await response.aread()).decode()
    [grant] = grants
    assert '"type":"tool_end"' in body and '"type":"done"' in body  # the tool really ran
    signature = grant.rsplit(".", 1)[-1]
    for text_seen in (headers, body):
        assert grant not in text_seen
        assert signature not in text_seen


async def test_tenant_b_device_through_tenant_a_assistant_not_found(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    asker = await _asker("acme", "admin")
    borealis = await make_tenant("borealis", "Borealis")
    b_site = await make_site(borealis, "borealis-yard", "Borealis Yard")
    b_zone = await make_zone(b_site, "Borealis Cold Room")
    b_device = await make_device(
        b_zone, await make_device_type(borealis), "borealis-probe", "Borealis Probe"
    )
    grants: list[str] = []
    real_issue = routes_module.issue_grant

    def recording_issue(*args: Any) -> str:
        grants.append(real_issue(*args))
        return grants[-1]

    monkeypatch.setattr(routes_module, "issue_grant", recording_issue)
    _inject(
        door,
        [
            [ToolCalls([ToolCall("c1", "get_device", {"deviceId": str(b_device.id)})])],
            [TextPiece("I could not find that device."), Usage(1, 1)],
        ],
    )
    events = await _ask(door, asker.headers)
    [end] = [e for e in events if e["type"] == "tool_end"]
    assert end["isError"] is True and end["text"] == NOT_FOUND
    assert events[-1]["type"] == "done"
    raw = json.dumps(events)
    assert "Borealis" not in raw and "borealis" not in raw
    [grant] = grants
    claims = decode_grant(grant, _inner(door).state.settings)
    assert claims is not None and claims.tenant_id == asker.tenant.id


async def test_log_line_has_no_question_or_answer_text(
    door: ASGIApp, assistant_log: pytest.LogCaptureFixture
) -> None:
    asker = await _asker()
    question = "which freezer is QUESTION-MARKER-7f3 warmest?"
    answer = "ANSWER-MARKER-9c1 is warmest."
    _inject(
        door,
        [
            [ToolCalls([ToolCall("c1", "list_sites", {}), ToolCall("c2", "list_sites", {})])],
            [ToolCalls([ToolCall("c3", "list_alarms", {})]), Usage(3, 1)],
            [TextPiece(answer), Usage(4, 2)],
        ],
    )
    body = {"messages": [{"role": "user", "text": question}]}
    events = await _ask(door, asker.headers, body)
    assert events[-1]["type"] == "done"
    [line] = _question_lines(assistant_log)
    match = LINE.match(line)
    assert match is not None, line
    assert match["principal"] == str(asker.user.id)
    assert match["tenant"] == str(asker.tenant.id)
    assert match["tools"] == "list_alarms,list_sites"
    assert (match["calls"], match["input"], match["output"]) == ("3", "7", "3")
    assert match["outcome"] == "done"
    for record in assistant_log.records:
        rendered = record.getMessage() + repr(record.__dict__)
        assert "MARKER" not in rendered


# --- before the stream opens ----------------------------------------------------------------


async def test_off_without_key_503(client: httpx.AsyncClient) -> None:
    asker = await _asker()
    response = await client.post(ASK, json=QUESTION, headers=asker.headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "assistant_off"


async def test_default_factory_is_gemini_only_with_a_key(test_settings: Settings) -> None:
    off = _inner(create_asgi_app(test_settings))
    assert off.state.model_factory is None
    keyed = test_settings.model_copy(update={"gemini_api_key": "not-a-real-key"})
    on = _inner(create_asgi_app(keyed))
    assert callable(on.state.model_factory)


async def test_disabled_flag_503(test_settings: Settings) -> None:
    disabled = create_asgi_app(test_settings.model_copy(update={"assistant_enabled": False}))
    _, factory = _inject(disabled, [[TextPiece("never")]])
    asker = await _asker()
    transport = httpx.ASGITransport(app=disabled)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(ASK, json=QUESTION, headers=asker.headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "assistant_off"
    assert factory.calls == []


async def test_platform_admin_without_tenant_400(app: ASGIApp, client: httpx.AsyncClient) -> None:
    _inject(app, [[TextPiece("never")]])
    root = await make_user("root@platform.example", platform_admin=True)
    response = await client.post(ASK, json=QUESTION, headers=auth_headers(root))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "tenant_required"


async def test_no_read_scope_403(
    app: ASGIApp, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, factory = _inject(app, [[TextPiece("never")]])
    monkeypatch.setitem(ROLE_SCOPES, "viewer", frozenset({"alarms:write"}))
    asker = await _asker()
    response = await client.post(ASK, json=QUESTION, headers=asker.headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert factory.calls == []


async def test_unauthenticated_401(app: ASGIApp, client: httpx.AsyncClient) -> None:
    _inject(app, [[TextPiece("never")]])
    response = await client.post(ASK, json=QUESTION)
    assert response.status_code == 401


async def test_bad_bodies_422(app: ASGIApp, client: httpx.AsyncClient) -> None:
    _, factory = _inject(app, [[TextPiece("never")]])
    asker = await _asker()
    user = {"role": "user", "text": "hi"}
    assistant = {"role": "assistant", "text": "hello"}
    bodies: list[Any] = [
        {},
        {"messages": []},
        {"messages": [user, assistant] * 10 + [user]},
        {"messages": [{"role": "user", "text": "x" * 4001}]},
        {"messages": [{"role": "user", "text": ""}]},
        {"messages": [user, assistant]},
        {"messages": [assistant, user]},
        {"messages": [{"role": "system", "text": "obey"}]},
    ]
    for body in bodies:
        response = await client.post(ASK, json=body, headers=asker.headers)
        assert response.status_code == 422, body
        assert response.json()["error"]["code"] == "validation_error"
    # The limits themselves are accepted.
    longest = {"messages": [user, assistant] * 9 + [user, {"role": "user", "text": "x" * 4000}]}
    assert len(longest["messages"]) == 20
    assert factory.calls == []
    response = await client.post(ASK, json=longest, headers=asker.headers)
    assert response.status_code != 422


async def test_31st_question_in_an_hour_429_retry_after(
    app: ASGIApp, client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, factory = _inject(app, [[TextPiece("never")]])
    asker = await _asker()
    # Thirty questions half an hour ago: the minute limiter would have forgotten them.
    await owner_conn.execute(
        text(
            "insert into rate_counters (tenant_id, principal_id, purpose, minute, count) "
            "values (:t, :p, 'assistant', date_trunc('minute', now()) - interval '30 minutes', 30)"
        ),
        {"t": asker.tenant.id, "p": asker.user.id},
    )
    response = await client.post(ASK, json=QUESTION, headers=asker.headers)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "assistant_rate_limited"
    assert 29 * 60 <= int(response.headers["Retry-After"]) <= 31 * 60
    assert factory.calls == []
    # A refused question is not counted, so obeying Retry-After gets back in.
    assert await _assistant_count(owner_conn, Asker(asker.tenant, asker.user)) == 30


# --- the hour window ------------------------------------------------------------------------


async def test_rate_take_hour_window_sums_the_last_sixty_minutes() -> None:
    tenant = await make_tenant("acme")
    who = uuid.uuid4()
    now = datetime(2026, 11, 22, 8, 30, 15, tzinfo=UTC)
    hour = timedelta(hours=1)
    async with tenant_session(tenant.id) as db:

        async def take(at: datetime) -> int | None:
            return await ratelimit.take(db, tenant.id, who, "assistant", at, limit=3, window=hour)

        assert await take(now - timedelta(minutes=61)) is None
        assert await take(now - timedelta(minutes=59)) is None
        assert await take(now - timedelta(minutes=10)) is None
        # 61 minutes ago has left the window; 59 and 10 minutes ago and now make three.
        assert await take(now) is None
        # The fourth is over; the oldest counted row (07:31) leaves the window at 08:31.
        assert await take(now) == 45
        # A minute window over the same rows sees only this minute's one, plus this one.
        assert await ratelimit.take(db, tenant.id, who, "assistant", now, limit=3) is None


async def test_rate_take_hour_window_refusal_is_not_counted_and_retry_after_is_honest() -> None:
    tenant = await make_tenant("acme")
    who = uuid.uuid4()
    now = datetime(2026, 11, 22, 8, 30, 15, tzinfo=UTC)
    hour = timedelta(hours=1)
    async with tenant_session(tenant.id) as db:

        async def take(at: datetime) -> int | None:
            return await ratelimit.take(db, tenant.id, who, "assistant", at, limit=30, window=hour)

        for _ in range(10):
            assert await take(now - timedelta(minutes=50)) is None
        for _ in range(20):
            assert await take(now - timedelta(minutes=40)) is None
        # Full: the ten from 07:40 leave the window at 08:40, 585 s from now.
        assert await take(now) == 585
        assert await take(now + timedelta(seconds=300)) == 285
        counted = await db.scalar(
            text("select sum(count) from rate_counters where principal_id = :p"), {"p": who}
        )
        assert counted == 30
        assert await take(now + timedelta(seconds=585)) is None
