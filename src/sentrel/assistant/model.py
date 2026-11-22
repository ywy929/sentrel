"""The model seam: what the loop asks of a model, and a scripted fake of one.

A session holds one question's conversation. ``turn()`` streams one model turn: text pieces
as they arrive, then the turn's tool calls (if any), then its token usage. The caller runs
the calls and hands the outcomes back with ``send_results`` before the next turn. Nothing
here knows any provider; ``gemini.py`` is the only adapter.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from mcp.types import Tool

from sentrel.assistant.mcp_client import ToolOutcome


@dataclass(frozen=True)
class TextPiece:
    text: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolCalls:
    calls: list[ToolCall]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    text: str


TurnEvent = TextPiece | ToolCalls | Usage


class ModelBusy(Exception):
    """The model is rate limited or unavailable; try again, after ``retry_after`` s if known."""

    def __init__(self, retry_after: int | None) -> None:
        super().__init__(f"model busy (retry after {retry_after})")
        self.retry_after = retry_after


class ModelSession(Protocol):
    def turn(self) -> AsyncIterator[TurnEvent]: ...

    async def send_results(self, results: list[tuple[ToolCall, ToolOutcome]]) -> None: ...


# Called with the system instruction, the tools and the thread.
ModelFactory = Callable[[str, list[Tool], list[ChatMessage]], ModelSession]

FakeItem = TextPiece | ToolCalls | Usage | Exception | asyncio.Event


class FakeModel:
    """A scripted model: one list of items per turn, replayed in order.

    An ``Exception`` item is raised where it sits; an ``asyncio.Event`` item blocks the
    turn until the event is set.
    """

    def __init__(self, turns: list[list[FakeItem]]) -> None:
        self._turns = list(turns)
        self.received: list[list[tuple[ToolCall, ToolOutcome]]] = []

    async def turn(self) -> AsyncIterator[TurnEvent]:
        if not self._turns:
            raise AssertionError("FakeModel has no turns left")
        for item in self._turns.pop(0):
            if isinstance(item, Exception):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
                continue
            yield item

    async def send_results(self, results: list[tuple[ToolCall, ToolOutcome]]) -> None:
        self.received.append(list(results))


@dataclass
class FakeFactory:
    """A ``ModelFactory`` that hands out one fake and records what it was called with."""

    fake: FakeModel
    calls: list[tuple[str, list[Tool], list[ChatMessage]]] = field(default_factory=list)

    def __call__(
        self, instruction: str, tools: list[Tool], thread: list[ChatMessage]
    ) -> ModelSession:
        self.calls.append((instruction, tools, thread))
        return self.fake


def fake_factory(fake: FakeModel) -> FakeFactory:
    return FakeFactory(fake)
