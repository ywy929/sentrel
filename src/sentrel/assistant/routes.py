"""``POST /api/v1/assistant/ask``: one question, answered as a stream of server-sent events.

Every refusal comes before the stream opens, as an ordinary error envelope: the assistant is
off (``503``), the caller is not a user in a tenant (``400``), holds none of the read scopes
(``403``), sent a bad thread (``422``), or has asked too often this hour (``429``). A question
is counted as soon as it is admitted, however it ends.

Once open, a producer task does the work: it mints a grant, opens one MCP session, runs the
loop under the question's deadline and puts each event on a queue. The response only drains
that queue. When the client leaves, the response closes its body iterator, whose cleanup
cancels the producer and waits for it (for at most ``CLEANUP_TIMEOUT_S``), so the MCP session
is closed before the request ends. Every stream ends with exactly one ``done`` or ``error``,
and every question logs one line on ``sentrel.assistant``, with names and counts only: never
the question or the answer.
"""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from mcp.types import Tool
from pydantic import BaseModel, Field, model_validator
from starlette.types import ASGIApp, Receive, Scope, Send

from sentrel import ratelimit
from sentrel.assistant.events import Done, Error, ErrorKind, Event, ToolStart, sse
from sentrel.assistant.loop import run_question
from sentrel.assistant.mcp_client import McpSessionLost, ToolOutcome, open_tools
from sentrel.assistant.model import (
    ChatMessage,
    ModelFactory,
    ModelSession,
    ToolCall,
    TurnEvent,
    Usage,
)
from sentrel.db.session import tenant_session
from sentrel.errors import AppError, BadRequest, Forbidden, ServiceUnavailable
from sentrel.identity.deps import TENANT_HEADER, CurrentPrincipal
from sentrel.identity.principal import Principal
from sentrel.mcp.grant import GRANT_READ_SCOPES, issue_grant
from sentrel.schemas import StorableText
from sentrel.settings import Settings

logger = logging.getLogger("sentrel.assistant")

router = APIRouter(prefix="/assistant", tags=["assistant"])

MAX_MESSAGES = 20
MAX_TEXT = 4000
HOURLY_LIMIT = 30
RATE_PURPOSE = "assistant"
QUESTION_TIMEOUT_S = 90.0
CLEANUP_TIMEOUT_S = 5.0
PRODUCER_NAME = "assistant-question"

TIMEOUT_SENTENCE = "That took too long; ask something narrower."
LOST_SENTENCE = "The assistant lost access to its tools; try again."
FAILED_SENTENCE = "Something went wrong while answering; try again."


class AskMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: Annotated[StorableText, Field(min_length=1, max_length=MAX_TEXT)]


class AskBody(BaseModel):
    """The whole thread, oldest first; the browser keeps it, the server stores nothing."""

    messages: list[AskMessage] = Field(min_length=1, max_length=MAX_MESSAGES)

    @model_validator(mode="after")
    def _starts_and_ends_with_the_user(self) -> Self:
        if self.messages[0].role != "user" or self.messages[-1].role != "user":
            raise ValueError("the thread must start and end with a user message")
        return self


async def _asking(request: Request, principal: CurrentPrincipal) -> Principal:
    """The checks before the body: the assistant is on, the caller is a user in a tenant
    holding at least one of the read scopes. In that order."""
    settings: Settings = request.app.state.settings
    if not settings.assistant_enabled or request.app.state.model_factory is None:
        raise ServiceUnavailable("assistant_off", "The assistant is not available")
    if principal.kind != "user" or principal.tenant_id is None:
        raise BadRequest(
            "tenant_required",
            "The assistant answers a signed-in user acting in a tenant; platform admins "
            f"choose one with {TENANT_HEADER}",
        )
    if not principal.scopes & GRANT_READ_SCOPES:
        raise Forbidden("Missing permission: one of " + ", ".join(sorted(GRANT_READ_SCOPES)))
    return principal


# Route introspection reads one scope per dependency; this one admits any of the three.
_asking.__dict__["__sentrel_scope__"] = "|".join(sorted(GRANT_READ_SCOPES))

Asking = Annotated[Principal, Depends(_asking)]


@dataclass
class _Tally:
    """What the question's log line reports: tool names and counts, never text."""

    tools: set[str] = field(default_factory=set)
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    outcome: str | None = None

    def see(self, event: Event) -> None:
        if isinstance(event, ToolStart):
            self.tools.add(event.name)
            self.calls += 1
        elif isinstance(event, Done):
            self.outcome = "done"
        elif isinstance(event, Error):
            self.outcome = event.kind


class _Counted:
    """A model session whose token usage is added to the tally as it streams."""

    def __init__(self, session: ModelSession, tally: _Tally) -> None:
        self._session = session
        self._tally = tally

    async def turn(self) -> AsyncIterator[TurnEvent]:
        async for item in self._session.turn():
            if isinstance(item, Usage):
                self._tally.input_tokens += item.input_tokens
                self._tally.output_tokens += item.output_tokens
            yield item

    async def send_results(self, results: list[tuple[ToolCall, ToolOutcome]]) -> None:
        await self._session.send_results(results)


@dataclass(frozen=True)
class _Question:
    principal: Principal
    settings: Settings
    app: ASGIApp
    factory: ModelFactory
    thread: list[ChatMessage]
    missing_scopes: list[str]


async def _produce(question: _Question, queue: asyncio.Queue[Event | None], tally: _Tally) -> None:
    """Run the question, putting each event on ``queue`` and ``None`` after the last.

    An exception ends the stream with one ``error`` unless a terminal event was already
    sent (a failure while closing the session is only logged).
    """

    def counted(instruction: str, tools: list[Tool], thread: list[ChatMessage]) -> ModelSession:
        return _Counted(question.factory(instruction, tools, thread), tally)

    def put(event: Event) -> None:
        tally.see(event)
        queue.put_nowait(event)

    def end(kind: ErrorKind, message: str) -> None:
        if tally.outcome is None:
            put(Error(kind=kind, message=message))

    deadline = asyncio.timeout(QUESTION_TIMEOUT_S)
    try:
        async with deadline:
            grant = issue_grant(question.principal, question.settings)
            async with open_tools(grant, question.settings, question.app) as tools:
                async for event in run_question(
                    tools, counted, question.thread, question.missing_scopes, datetime.now(UTC)
                ):
                    put(event)
    except Exception as error:
        if isinstance(error, TimeoutError) and deadline.expired():
            end("timeout", TIMEOUT_SENTENCE)
        elif isinstance(error, McpSessionLost):
            logger.error("assistant lost its MCP session", exc_info=True)
            end("failed", LOST_SENTENCE)
        else:
            logger.error("assistant answer failed", exc_info=True)
            end("failed", FAILED_SENTENCE)
    finally:
        queue.put_nowait(None)


async def _stream(question: _Question) -> AsyncGenerator[bytes]:
    started = time.monotonic()
    tally = _Tally()
    queue: asyncio.Queue[Event | None] = asyncio.Queue()
    producer = asyncio.create_task(_produce(question, queue, tally), name=PRODUCER_NAME)
    try:
        while (event := await queue.get()) is not None:
            yield sse(event)
        if tally.outcome is None:
            # The producer died of a BaseException its handlers leave alone.
            [died] = await asyncio.gather(producer, return_exceptions=True)
            logger.error(
                "assistant producer ended without an answer",
                exc_info=died if isinstance(died, BaseException) else None,
            )
            stray = Error(kind="failed", message=FAILED_SENTENCE)
            tally.see(stray)
            yield sse(stray)
    finally:
        producer.cancel()
        # The server cancels this response's scope when the client leaves; shield the wait,
        # or it would be cancelled too and the MCP session would outlive the request. Bound
        # it, so a session stuck closing cannot hold the request. (``wait``, not ``gather``:
        # a cancelled gather would cancel the producer again.)
        with anyio.move_on_after(CLEANUP_TIMEOUT_S, shield=True) as cleanup:
            await asyncio.wait({producer})
        if cleanup.cancelled_caught:
            logger.error("assistant producer did not stop within %s s", CLEANUP_TIMEOUT_S)
        _log(question.principal, tally, started)


class _ClosingStreamingResponse(StreamingResponse):
    """A streaming response that closes its body generator however sending ends.

    Starlette never closes it. When the client leaves while a send is blocked (a slow
    reader), the generator stays suspended at its ``yield``, and its cleanup would wait for
    garbage collection.
    """

    def __init__(self, content: AsyncGenerator[bytes], headers: dict[str, str]) -> None:
        super().__init__(content, media_type="text/event-stream", headers=headers)
        self._content = content

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._content.aclose()


def _log(principal: Principal, tally: _Tally, started: float) -> None:
    principal_id, tenant_id = str(principal.id), str(principal.tenant_id)
    tools = ",".join(sorted(tally.tools))
    outcome = tally.outcome or "cancelled"
    ms = round((time.monotonic() - started) * 1000)
    logger.info(
        "assistant question principal=%s tenant=%s tools=%s calls=%d input_tokens=%d "
        "output_tokens=%d outcome=%s ms=%d",
        principal_id,
        tenant_id,
        tools,
        tally.calls,
        tally.input_tokens,
        tally.output_tokens,
        outcome,
        ms,
        extra={
            "principal": principal_id,
            "tenant": tenant_id,
            "tools": tools,
            "calls": tally.calls,
            "input_tokens": tally.input_tokens,
            "output_tokens": tally.output_tokens,
            "outcome": outcome,
            "ms": ms,
        },
    )


@router.post(
    "/ask",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
    summary="Ask the assistant a question; the answer streams as server-sent events",
)
async def ask(request: Request, principal: Asking, body: AskBody) -> StreamingResponse:
    """Answer one question from the thread, as server-sent events.

    Each event is one ``data:`` line of JSON and a blank line: ``tool_start``, ``tool_end``,
    ``text``, then exactly one ``done`` or ``error``.
    """
    assert principal.tenant_id is not None
    settings: Settings = request.app.state.settings
    async with tenant_session(principal.tenant_id) as db:
        wait = await ratelimit.take(
            db,
            principal.tenant_id,
            principal.id,
            RATE_PURPOSE,
            datetime.now(UTC),
            limit=HOURLY_LIMIT,
            window=timedelta(hours=1),
        )
    if wait is not None:
        raise AppError(
            "assistant_rate_limited",
            "Too many questions this hour; wait and try again",
            429,
            headers={"Retry-After": str(wait)},
        )
    question = _Question(
        principal=principal,
        settings=settings,
        app=request.app,
        factory=request.app.state.model_factory,
        thread=[ChatMessage(m.role, m.text) for m in body.messages],
        missing_scopes=sorted(GRANT_READ_SCOPES - principal.scopes),
    )
    return _ClosingStreamingResponse(
        _stream(question), headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
