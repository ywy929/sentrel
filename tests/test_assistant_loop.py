"""The capped assistant loop, driven by a scripted model over real MCP tools."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from mcp.types import Tool
from starlette.types import ASGIApp

from sentrel.assistant.events import Done, Error, Event, Text, ToolEnd, ToolStart, sse
from sentrel.assistant.loop import CAP_SENTENCE, run_question
from sentrel.assistant.mcp_client import McpSessionLost, McpTools, ToolOutcome, open_tools
from sentrel.assistant.model import (
    ChatMessage,
    FakeModel,
    ModelBusy,
    TextPiece,
    ToolCall,
    ToolCalls,
    Usage,
    fake_factory,
)
from sentrel.identity.principal import ROLE_SCOPES, Principal
from sentrel.mcp.grant import issue_grant
from sentrel.settings import Settings
from tests.factories import make_site, make_tenant, make_user

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
THREAD = [ChatMessage("user", "how are my sites?")]


async def _collect(
    tools: McpTools, fake: FakeModel, missing: list[str] | None = None
) -> list[Event]:
    return [
        event async for event in run_question(tools, fake_factory(fake), THREAD, missing or [], NOW)
    ]


@asynccontextmanager
async def _open(door: ASGIApp, settings: Settings) -> AsyncIterator[McpTools]:
    tenant = await make_tenant("acme")
    await make_site(tenant, "depot-north", "Depot North")
    user = await make_user("admin@acme.example", tenant=tenant, role="admin")
    principal = Principal(
        kind="user",
        id=user.id,
        tenant_id=tenant.id,
        scopes=ROLE_SCOPES["admin"],
        platform_admin=False,
    )
    async with open_tools(issue_grant(principal, settings), settings, door) as opened:
        yield opened


class StubTools:
    """Stands in for ``McpTools`` where a test needs control over a call."""

    def __init__(self, call: Callable[[str, dict[str, Any]], Any]) -> None:
        self.tools: list[Tool] = []
        self._call = call

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return await self._call(name, arguments)  # type: ignore[no-any-return]


def _ok(text: str = "ok", structured: dict[str, Any] | None = None) -> ToolOutcome:
    return ToolOutcome(text=text, structured=structured, is_error=False)


def _calls(n: int, name: str = "list_sites", start: int = 1) -> ToolCalls:
    return ToolCalls([ToolCall(f"c{i}", name, {}) for i in range(start, start + n)])


def _terminals(events: list[Event]) -> list[Event]:
    return [e for e in events if isinstance(e, Done | Error)]


async def test_text_only_answer_streams_then_done(door: ASGIApp, test_settings: Settings) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel([[TextPiece("Hello "), TextPiece("there"), Usage(10, 4)]])
        events = await _collect(tools, fake)
        assert events == [
            Text(delta="Hello "),
            Text(delta="there"),
            Done(input_tokens=10, output_tokens=4, tool_calls=0),
        ]


async def test_factory_gets_instruction_tools_and_thread(
    door: ASGIApp, test_settings: Settings
) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel([[TextPiece("hi"), Usage(1, 1)]])
        factory = fake_factory(fake)
        _ = [e async for e in run_question(tools, factory, THREAD, ["alarms:read"], NOW)]
        instruction, given_tools, thread = factory.calls[0]
        assert "2026-11-22T09:00:00Z" in instruction
        assert given_tools is tools.tools
        assert thread is THREAD


async def test_tool_then_answer_events_in_order(door: ASGIApp, test_settings: Settings) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel(
            [
                [ToolCalls([ToolCall("c1", "list_sites", {})]), Usage(5, 1)],
                [TextPiece("One site."), Usage(8, 3)],
            ]
        )
        events = await _collect(tools, fake)
        kinds = [e.type for e in events]
        assert kinds == ["tool_start", "tool_end", "text", "done"]
        start, end = events[0], events[1]
        assert isinstance(start, ToolStart) and start.name == "list_sites" and start.id == "c1"
        assert isinstance(end, ToolEnd) and end.id == "c1" and not end.is_error
        assert "Depot North" in end.text
        assert events[3] == Done(input_tokens=13, output_tokens=4, tool_calls=1)
        assert len(fake.received) == 1


async def test_usage_totals_in_done(door: ASGIApp, test_settings: Settings) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel(
            [
                [_calls(1), Usage(100, 7)],
                [_calls(1, start=2), Usage(200, 9)],
                [TextPiece("x"), Usage(300, 11)],
            ]
        )
        done = (await _collect(tools, fake))[-1]
        assert done == Done(input_tokens=600, output_tokens=27, tool_calls=2)


async def test_cap_splits_a_turn_and_tells_model_partial() -> None:
    ran: list[str] = []

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        ran.append(name)
        return _ok()

    fake = FakeModel([[_calls(12)], [TextPiece("partial answer")]])
    events = await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    assert len(ran) == 10
    assert [e.type for e in events].count("tool_start") == 10
    assert [e.type for e in events].count("tool_end") == 10
    (results,) = fake.received
    assert [c.id for c, _ in results] == [f"c{i}" for i in range(1, 13)]
    assert all(not o.is_error for _, o in results[:10])
    for _, outcome in results[10:]:
        assert outcome == ToolOutcome(text=CAP_SENTENCE, structured=None, is_error=True)
    assert events[-1] == Done(input_tokens=0, output_tokens=0, tool_calls=10)


async def test_calls_after_cap_end_too_many_steps() -> None:
    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok()

    fake = FakeModel([[_calls(12)], [_calls(1, start=13)]])
    events = await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    last = events[-1]
    assert isinstance(last, Error) and last.kind == "too_many_steps"
    assert len(fake.received) == 1


async def test_parallel_at_most_three() -> None:
    running = peak = 0

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return _ok()

    fake = FakeModel([[_calls(8)], [TextPiece("done")]])
    await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    assert peak == 3


async def test_results_returned_in_call_order() -> None:
    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        # Earlier calls finish later.
        await asyncio.sleep(0.05 - 0.01 * int(arguments["n"]))
        return _ok(f"result {arguments['n']}")

    fake = FakeModel(
        [
            [ToolCalls([ToolCall(f"c{i}", "t", {"n": i}) for i in range(4)])],
            [TextPiece("x")],
        ]
    )
    await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    (results,) = fake.received
    assert [o.text for _, o in results] == [f"result {i}" for i in range(4)]
    assert [c.id for c, _ in results] == ["c0", "c1", "c2", "c3"]


async def test_tool_text_trimmed_to_2000_in_event_not_in_model() -> None:
    big = "y" * 5000

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok(big)

    fake = FakeModel([[_calls(1)], [TextPiece("x")]])
    events = await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    end = next(e for e in events if isinstance(e, ToolEnd))
    assert end.text == "y" * 2000
    assert fake.received[0][0][1].text == big


async def test_large_structured_content_passes_to_send_results_unchanged() -> None:
    structured = {"rows": ["z" * 100] * 400}
    assert len(json.dumps(structured)) > 20000

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok("summary", structured)

    fake = FakeModel([[_calls(1)], [TextPiece("x")]])
    events = await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    assert fake.received[0][0][1].structured == structured
    end = next(e for e in events if isinstance(e, ToolEnd))
    assert end.text == "summary"


async def test_empty_turn_is_no_answer(door: ASGIApp, test_settings: Settings) -> None:
    async with _open(door, test_settings) as tools:
        events = await _collect(tools, FakeModel([[Usage(3, 0)]]))
        assert len(events) == 1
        assert isinstance(events[0], Error) and events[0].kind == "no_answer"


async def test_model_busy_mid_question_after_a_tool(door: ASGIApp, test_settings: Settings) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel([[_calls(1)], [ModelBusy(retry_after=17)]])
        events = await _collect(tools, fake)
        assert [e.type for e in events] == ["tool_start", "tool_end", "error"]
        error = events[-1]
        assert isinstance(error, Error)
        assert error.kind == "model_busy" and error.retry_after == 17


async def test_model_busy_from_send_results_is_model_busy() -> None:
    class Busy(FakeModel):
        async def send_results(self, results: Any) -> None:
            raise ModelBusy(None)

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok()

    events = await _collect(StubTools(call), Busy([[_calls(1)]]))  # type: ignore[arg-type]
    last = events[-1]
    assert isinstance(last, Error) and last.kind == "model_busy" and last.retry_after is None


async def test_unknown_tool_and_bad_arguments_return_error_outcome_to_model(
    door: ASGIApp, test_settings: Settings
) -> None:
    async with _open(door, test_settings) as tools:
        fake = FakeModel(
            [
                [
                    ToolCalls(
                        [
                            ToolCall("c1", "no_such_tool", {}),
                            ToolCall("c2", "get_device", {"device_id": 12345}),
                        ]
                    )
                ],
                [TextPiece("sorry")],
            ]
        )
        events = await _collect(tools, fake)
        (results,) = fake.received
        assert [o.is_error for _, o in results] == [True, True]
        ends = [e for e in events if isinstance(e, ToolEnd)]
        assert [e.is_error for e in ends] == [True, True]
        assert isinstance(events[-1], Done)


async def test_other_exceptions_propagate() -> None:
    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        raise McpSessionLost(401)

    fake = FakeModel([[_calls(2)]])
    with pytest.raises(McpSessionLost):
        await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    with pytest.raises(AssertionError):
        await _collect(StubTools(call), FakeModel([]))  # type: ignore[arg-type]


def test_sse_encodes_camel_case_data_line() -> None:
    raw = sse(Error(kind="model_busy", message="m", retry_after=5))
    assert raw.startswith(b"data: ") and raw.endswith(b"\n\n")
    assert json.loads(raw[6:]) == {
        "type": "error",
        "kind": "model_busy",
        "message": "m",
        "retryAfter": 5,
    }
    done = json.loads(sse(Done(input_tokens=1, output_tokens=2, tool_calls=3))[6:])
    assert done == {"type": "done", "inputTokens": 1, "outputTokens": 2, "toolCalls": 3}
    end = json.loads(sse(ToolEnd(id="c1", ms=4, is_error=True, text="t"))[6:])
    assert end == {"type": "tool_end", "id": "c1", "ms": 4, "isError": True, "text": "t"}


_Script = Callable[[], list[list[Any]]]
TERMINAL_CASES: dict[str, _Script] = {
    "text": lambda: [[TextPiece("a"), Usage(1, 1)]],
    "tool_then_text": lambda: [[_calls(1)], [TextPiece("a")]],
    "empty": lambda: [[]],
    "busy_first": lambda: [[ModelBusy(3)]],
    "busy_after_tool": lambda: [[_calls(1)], [ModelBusy(None)]],
    "too_many": lambda: [[_calls(12)], [_calls(1, start=13)]],
    "cap_then_text": lambda: [[_calls(12)], [TextPiece("a")]],
}


@pytest.mark.parametrize("case", sorted(TERMINAL_CASES))
async def test_exactly_one_terminal_event(case: str) -> None:
    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok()

    events = await _collect(StubTools(call), FakeModel(TERMINAL_CASES[case]()))  # type: ignore[arg-type]
    assert len(_terminals(events)) == 1
    assert isinstance(events[-1], Done | Error)


async def test_tools_then_empty_final_turn_is_no_answer() -> None:
    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return _ok()

    events = await _collect(StubTools(call), FakeModel([[_calls(1)], [Usage(2, 0)]]))  # type: ignore[arg-type]
    assert [e.type for e in events] == ["tool_start", "tool_end", "error"]
    assert isinstance(events[-1], Error) and events[-1].kind == "no_answer"


async def test_failed_call_cancels_sibling_and_leaves_no_task() -> None:
    before = asyncio.all_tasks()
    sibling_cancelled = asyncio.Event()

    async def call(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if arguments["n"] == 0:
            await asyncio.sleep(0.01)
            raise McpSessionLost(401)
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise
        return _ok()

    fake = FakeModel([[ToolCalls([ToolCall(f"c{i}", "t", {"n": i}) for i in range(2)])]])
    with pytest.raises(McpSessionLost):
        await _collect(StubTools(call), fake)  # type: ignore[arg-type]
    assert sibling_cancelled.is_set()
    assert asyncio.all_tasks() <= before
