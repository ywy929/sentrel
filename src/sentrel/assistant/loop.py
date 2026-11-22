"""The capped assistant loop: ask the model, run its tool calls, repeat until it answers.

At most ``MAX_CALLS`` tool calls run per question, ``PARALLEL`` at a time. Calls over the
budget are answered with an error outcome the model can read. Every question ends with
exactly one terminal event, ``done`` or ``error``. A ``ModelBusy`` raised at any point
becomes ``error``/``model_busy``; every other exception (a lost MCP session, a bug)
propagates to the caller, which maps it. The loop sets no deadline: the caller owns it.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import datetime

from sentrel.assistant.events import Done, Error, Event, Text, ToolEnd, ToolStart
from sentrel.assistant.mcp_client import McpTools, ToolOutcome
from sentrel.assistant.model import (
    ChatMessage,
    ModelBusy,
    ModelFactory,
    TextPiece,
    ToolCall,
    ToolCalls,
    Usage,
)
from sentrel.assistant.prompt import system_instruction

MAX_CALLS = 10
PARALLEL = 3
EVENT_TEXT_LIMIT = 2000
CAP_SENTENCE = (
    "Tool-call limit reached; answer with what you have and say the figures may be partial."
)


async def _run_calls(
    tools: McpTools, calls: list[ToolCall], queue: asyncio.Queue[Event | None]
) -> list[ToolOutcome]:
    semaphore = asyncio.Semaphore(PARALLEL)

    async def one(call: ToolCall) -> ToolOutcome:
        async with semaphore:
            await queue.put(ToolStart(id=call.id, name=call.name, arguments=call.arguments))
            started = time.monotonic()
            outcome = await tools.call(call.name, call.arguments)
            await queue.put(
                ToolEnd(
                    id=call.id,
                    ms=round((time.monotonic() - started) * 1000),
                    is_error=outcome.is_error,
                    text=outcome.text[:EVENT_TEXT_LIMIT],
                )
            )
            return outcome

    try:
        tasks = [asyncio.create_task(one(call)) for call in calls]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    finally:
        await queue.put(None)


async def _execute(
    tools: McpTools, calls: list[ToolCall]
) -> AsyncIterator[Event | list[ToolOutcome]]:
    """Yield tool events as they happen, then the outcomes in call order.

    A failed call cancels its siblings and its exception is raised after the events.
    """
    queue: asyncio.Queue[Event | None] = asyncio.Queue()
    runner = asyncio.create_task(_run_calls(tools, calls, queue))
    try:
        while (event := await queue.get()) is not None:
            yield event
        yield await runner
    finally:
        if not runner.done():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)


async def run_question(
    tools: McpTools,
    factory: ModelFactory,
    thread: list[ChatMessage],
    missing_scopes: list[str],
    now: datetime,
) -> AsyncIterator[Event]:
    """Run one question to its terminal event.

    Emits ``text`` for model text, ``tool_start``/``tool_end`` for each call that runs
    (calls refused over the cap emit nothing, but are answered to the model), then exactly
    one ``done`` or ``error``. A question that produced no text at all ends in
    ``error``/``no_answer``, even when tools ran. ``ModelBusy`` becomes
    ``error``/``model_busy``; any other exception propagates.
    """
    session = factory(system_instruction(missing_scopes, now), tools.tools, thread)
    input_tokens = output_tokens = ran = 0
    wrote_text = False
    try:
        while True:
            calls: list[ToolCall] = []
            async for item in session.turn():
                if isinstance(item, TextPiece):
                    if item.text:
                        wrote_text = True
                        yield Text(delta=item.text)
                elif isinstance(item, ToolCalls):
                    calls.extend(item.calls)
                elif isinstance(item, Usage):
                    input_tokens += item.input_tokens
                    output_tokens += item.output_tokens
            if not calls:
                if not wrote_text:
                    yield Error(kind="no_answer", message="The model gave no answer.")
                else:
                    yield Done(
                        input_tokens=input_tokens, output_tokens=output_tokens, tool_calls=ran
                    )
                return
            remaining = MAX_CALLS - ran
            if remaining <= 0:
                yield Error(
                    kind="too_many_steps",
                    message="The model kept asking for tools after the call limit.",
                )
                return
            allowed, refused = calls[:remaining], calls[remaining:]
            outcomes: list[ToolOutcome] = []
            async for step in _execute(tools, allowed):
                if isinstance(step, list):
                    outcomes = step
                else:
                    yield step
            ran += len(allowed)
            refusal = ToolOutcome(text=CAP_SENTENCE, structured=None, is_error=True)
            results = list(zip(allowed, outcomes, strict=True))
            results += [(call, refusal) for call in refused]
            await session.send_results(results)
    except ModelBusy as busy:
        yield Error(
            kind="model_busy",
            message="The model is busy; try again shortly.",
            retry_after=busy.retry_after,
        )
