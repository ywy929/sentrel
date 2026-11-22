"""The model seam: the fake, the Gemini adapter against a replaying fake SDK, the prompt."""

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from google.genai import errors, types
from mcp.types import Tool

from sentrel.assistant.gemini import GeminiSession, gemini_factory
from sentrel.assistant.mcp_client import ToolOutcome
from sentrel.assistant.model import (
    ChatMessage,
    FakeModel,
    ModelBusy,
    ModelSession,
    TextPiece,
    ToolCall,
    ToolCalls,
    Usage,
    fake_factory,
)
from sentrel.assistant.prompt import system_instruction
from sentrel.identity.principal import SERVICE_SCOPES, Principal
from sentrel.mcp.principal import bind_principal
from sentrel.mcp.server import build_server
from sentrel.settings import Settings
from tests.conftest import LIVE_GEMINI_API_KEY

SRC = Path(__file__).resolve().parent.parent / "src" / "sentrel"
NOW = datetime(2026, 11, 22, 9, 30, tzinfo=UTC)


class FakeModels:
    """Stands in for ``client.aio.models``: each streaming call replays one scripted reply.

    A reply is a list of provider-typed chunks, or an exception raised on the call; an
    exception inside a chunk list is raised mid-stream, after the chunks before it.
    """

    def __init__(self, replies: list[list[Any] | BaseException]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def generate_content_stream(
        self, *, model: str, contents: Any, config: Any = None
    ) -> AsyncIterator[types.GenerateContentResponse]:
        self.requests.append({"model": model, "contents": list(contents), "config": config})
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply

        async def stream() -> AsyncIterator[types.GenerateContentResponse]:
            for chunk in reply:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk

        return stream()


def chunk(
    *parts: types.Part, usage: types.GenerateContentResponseUsageMetadata | None = None
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))],
        usage_metadata=usage,
    )


def call_part(
    name: str, args: dict[str, Any], id: str | None = None, sig: bytes | None = None
) -> types.Part:
    return types.Part(
        function_call=types.FunctionCall(id=id, name=name, args=args), thought_signature=sig
    )


def usage(
    prompt: int, candidates: int, thoughts: int | None = None
) -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=candidates, thoughts_token_count=thoughts
    )


TOOLS = [
    Tool(
        name="list_sites",
        description="Lists the sites.",
        inputSchema={
            "type": "object",
            "properties": {"cursor": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        },
    ),
    Tool(
        name="get_device",
        description="One device.",
        inputSchema={
            "type": "object",
            "properties": {"deviceId": {"type": "string", "format": "uuid"}},
            "required": ["deviceId"],
        },
    ),
]
THREAD = [
    ChatMessage(role="user", text="hello"),
    ChatMessage(role="assistant", text="hi"),
    ChatMessage(role="user", text="which sites?"),
]
OK = ToolOutcome(text="2 sites", structured={"sites": [], "nextCursor": None}, is_error=False)


def session(models: FakeModels) -> GeminiSession:
    return GeminiSession(models, "gemini-test", "be honest", TOOLS, THREAD)


async def drain(model: ModelSession) -> list[TextPiece | ToolCalls | Usage]:
    return [event async for event in model.turn()]


# --- the fake model ------------------------------------------------------------------------


async def test_fake_model_replays_turns_records_results_and_blocks() -> None:
    gate = asyncio.Event()
    call = ToolCall(id="c1", name="list_sites", arguments={})
    fake = FakeModel(
        [
            [TextPiece("a"), ToolCalls([call]), Usage(3, 4)],
            [TextPiece("b"), gate, TextPiece("c")],
            [TextPiece("d"), RuntimeError("boom")],
        ]
    )
    factory = fake_factory(fake)
    model = factory("instr", TOOLS, THREAD)
    assert factory.calls == [("instr", TOOLS, THREAD)]
    assert await drain(model) == [TextPiece("a"), ToolCalls([call]), Usage(3, 4)]
    await model.send_results([(call, OK)])
    assert fake.received == [[(call, OK)]]

    seen: list[Any] = []

    async def consume() -> None:
        async for event in model.turn():
            seen.append(event)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    assert seen == [TextPiece("b")]
    gate.set()
    await task
    assert seen == [TextPiece("b"), TextPiece("c")]

    events: list[Any] = []
    with pytest.raises(RuntimeError, match="boom"):
        async for event in model.turn():
            events.append(event)
    assert events == [TextPiece("d")]


# --- the Gemini adapter --------------------------------------------------------------------


async def test_gemini_request_shape_afc_off_and_declarations() -> None:
    models = FakeModels([[chunk(types.Part(text="ok"), usage=usage(10, 2))]])
    await drain(session(models))
    request = models.requests[0]
    assert request["model"] == "gemini-test"
    config = request["config"]
    assert isinstance(config, types.GenerateContentConfig)
    assert config.automatic_function_calling is not None
    assert config.automatic_function_calling.disable is True
    assert config.system_instruction == "be honest"
    assert config.tools is not None
    tool = config.tools[0]
    assert isinstance(tool, types.Tool)
    declarations = tool.function_declarations or []
    assert [d.name for d in declarations] == ["list_sites", "get_device"]
    cursor = declarations[0].parameters.properties["cursor"]  # type: ignore[union-attr,index]
    assert cursor.type == types.Type.STRING and cursor.nullable is True
    assert [(c.role, c.parts[0].text) for c in request["contents"]] == [  # type: ignore[index]
        ("user", "hello"),
        ("model", "hi"),
        ("user", "which sites?"),
    ]


async def test_gemini_ids_unique_across_turns_and_echo_provider_id() -> None:
    models = FakeModels(
        [
            [
                chunk(call_part("list_sites", {}, id="p-1")),
                chunk(call_part("get_device", {"deviceId": "d"}, id="")),
            ],
            [chunk(call_part("list_sites", {"cursor": "x"}))],
            [chunk(types.Part(text="done"))],
        ]
    )
    model = session(models)
    first = [e for e in await drain(model) if isinstance(e, ToolCalls)]
    assert len(first) == 1
    calls = first[0].calls
    assert [(c.id, c.name, c.arguments) for c in calls] == [
        ("c1", "list_sites", {}),
        ("c2", "get_device", {"deviceId": "d"}),
    ]
    await model.send_results([(calls[0], OK), (calls[1], ToolOutcome("nope", None, True))])
    second = [e for e in await drain(model) if isinstance(e, ToolCalls)][0].calls
    assert [c.id for c in second] == ["c3"]
    await model.send_results([(second[0], OK)])
    await drain(model)

    replies = models.requests[1]["contents"][-1]
    assert replies.role == "user"
    responses = [p.function_response for p in replies.parts]
    assert [(r.id, r.name) for r in responses] == [("p-1", "list_sites"), ("", "get_device")]
    assert responses[0].response == {"output": "2 sites", "structured": OK.structured}
    assert responses[1].response == {"error": "nope"}
    last = models.requests[2]["contents"][-1].parts[0].function_response
    assert (last.id, last.name) == (None, "list_sites")


async def test_gemini_large_structured_content_not_sent() -> None:
    big = ToolOutcome(text="many", structured={"rows": ["x" * 100] * 250}, is_error=False)
    models = FakeModels([[chunk(call_part("list_sites", {}))], [chunk(types.Part(text="ok"))]])
    model = session(models)
    call = [e for e in await drain(model) if isinstance(e, ToolCalls)][0].calls[0]
    await model.send_results([(call, big)])
    await drain(model)
    response = models.requests[1]["contents"][-1].parts[0].function_response.response
    assert response == {"output": "many"}


async def test_gemini_appends_raw_parts_with_signature() -> None:
    signed = call_part("list_sites", {}, id="p-1", sig=b"\x01sig")
    trailing = types.Part(text="", thought_signature=b"\x02tail")
    turn = [chunk(types.Part(text="Looking ")), chunk(signed), chunk(trailing)]
    models = FakeModels([turn, [chunk(types.Part(text="ok"))]])
    model = session(models)
    call = [e for e in await drain(model) if isinstance(e, ToolCalls)][0].calls[0]
    await model.send_results([(call, OK)])
    await drain(model)
    history = models.requests[1]["contents"]
    model_turn = history[-2]
    assert model_turn.role == "model"
    assert model_turn.parts == [turn[0].candidates[0].content.parts[0], signed, trailing]
    assert model_turn.parts[1].thought_signature == b"\x01sig"
    assert model_turn.parts[2].thought_signature == b"\x02tail"


async def test_gemini_thought_text_hidden_and_thinking_tokens_counted() -> None:
    models = FakeModels(
        [
            [
                chunk(types.Part(text="planning the answer", thought=True)),
                chunk(types.Part(text="Two "), usage=usage(100, 3, 40)),
                chunk(types.Part(text="sites."), usage=usage(120, 7, 50)),
            ]
        ]
    )
    events = await drain(session(models))
    assert events == [TextPiece("Two "), TextPiece("sites."), Usage(120, 57)]


async def test_gemini_usage_without_thoughts_or_metadata() -> None:
    models = FakeModels([[chunk(types.Part(text="a"), usage=usage(9, 4))], [chunk()]])
    model = session(models)
    assert await drain(model) == [TextPiece("a"), Usage(9, 4)]
    assert await drain(model) == [Usage(0, 0)]


def _quota(details: list[dict[str, Any]] | None = None) -> errors.ClientError:
    body: dict[str, Any] = {
        "error": {"code": 429, "message": "Quota exceeded.", "status": "RESOURCE_EXHAUSTED"}
    }
    if details is not None:
        body["error"]["details"] = details
    return errors.ClientError(429, body)


RETRY_INFO = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "36.4s"}


@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (_quota([{"@type": "type.googleapis.com/google.rpc.QuotaFailure"}, RETRY_INFO]), 37),
        (_quota(), None),
        (
            errors.ServerError(
                503,
                {"error": {"code": 503, "message": "Overloaded.", "status": "UNAVAILABLE"}},
                httpx.Response(503, headers={"Retry-After": "12"}),
            ),
            12,
        ),
        (errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL"}}), None),
        (errors.ServerError(504, {"error": {"code": 504, "status": "DEADLINE_EXCEEDED"}}), None),
        (errors.ClientError(400, {"error": {"code": 400, "status": "RESOURCE_EXHAUSTED"}}), None),
        (httpx.ReadTimeout("slow"), None),
        (httpx.ConnectTimeout("slow to connect"), None),
        (httpx.ConnectError("refused"), None),
    ],
)
async def test_gemini_429_and_503_become_model_busy_with_retry_after(
    error: Exception, retry_after: int | None
) -> None:
    for models in (
        FakeModels([error]),
        FakeModels([[chunk(types.Part(text="partial")), error]]),
    ):
        with pytest.raises(ModelBusy) as raised:
            await drain(session(models))
        assert raised.value.retry_after == retry_after
        assert raised.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [
        errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}}),
        errors.ClientError(403, {"error": {"code": 403, "status": "PERMISSION_DENIED"}}),
        ValueError("bad"),
        httpx.RemoteProtocolError("garbled"),
    ],
)
async def test_gemini_other_error_reraised(error: Exception) -> None:
    with pytest.raises(type(error)) as raised:
        await drain(session(FakeModels([error])))
    assert raised.value is error


def test_gemini_factory_needs_a_key_and_makes_the_client_on_first_use() -> None:
    import sentrel.assistant.gemini as gemini

    gemini._client.cache_clear()  # another test may have made one already
    with pytest.raises(ValueError):
        gemini_factory(Settings(gemini_api_key=None))
    factory = gemini_factory(Settings(gemini_api_key="k", assistant_model="m"))
    assert gemini._client.cache_info().currsize == 0  # nothing until first use
    first = factory("i", TOOLS, THREAD)
    second = factory("i", TOOLS, THREAD)
    assert isinstance(first, GeminiSession) and first is not second
    assert gemini._client.cache_info().currsize == 1
    gemini._client.cache_clear()


def test_only_gemini_module_imports_genai() -> None:
    pattern = re.compile(r"^\s*(from\s+google(\.genai|\s+import\s+genai)|import\s+google\.genai)")
    importers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if any(pattern.match(line) for line in path.read_text().splitlines())
    }
    assert importers == {"assistant/gemini.py"}


# --- the system instruction ----------------------------------------------------------------


def test_system_instruction_names_missing_scopes() -> None:
    full = system_instruction([], NOW)
    for phrase in ("site_overview", "reporting", "silent", "unknown", "2026-11-22T09:30:00Z"):
        assert phrase in full

    limited = system_instruction(["telemetry:read", "alarms:read"], NOW)
    assert limited.startswith(full)
    extra = limited[len(full) :].strip().splitlines()
    assert len(extra) == 2
    assert all('"you lack access' in line for line in extra)
    assert "readings" in extra[0] and "alarms" in extra[1]
    assert "sites" not in " ".join(extra)


def test_system_instruction_gives_every_reason_for_unknown_liveness() -> None:
    full = system_instruction([], NOW)
    assert "not been judged yet" not in full
    for reason in (
        "never reported",
        "no reporting interval",
        "out of service",
        "gateway is silent",
        "vendor feed is down",
    ):
        assert reason in full, reason


def test_system_instruction_needs_an_aware_time() -> None:
    with pytest.raises(ValueError):
        system_instruction([], NOW.replace(tzinfo=None))


# --- the real model ------------------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(not LIVE_GEMINI_API_KEY, reason="SENTREL_GEMINI_API_KEY is not set")
async def test_live_declarations_accepted() -> None:
    everything = Principal(
        kind="service",
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        scopes=SERVICE_SCOPES,
        platform_admin=False,
    )
    with bind_principal(everything):
        tools = await build_server().list_tools()
    settings = Settings(gemini_api_key=LIVE_GEMINI_API_KEY)
    model = gemini_factory(settings)(
        system_instruction([], datetime.now(UTC)),
        tools,
        [ChatMessage(role="user", text="Which sites can I see?")],
    )
    events: Sequence[TextPiece | ToolCalls | Usage] = await drain(model)
    assert any(isinstance(e, ToolCalls) and e.calls for e in events) or any(
        isinstance(e, TextPiece) and e.text for e in events
    )
