"""The Gemini adapter: the one module that imports ``google.genai``.

Automatic function calling is off: the loop runs every tool call itself. Each model turn's
streamed parts go into the history unchanged, so thought signatures come back to the model
exactly as it sent them.
"""

import functools
import json
import math
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx
from google import genai
from google.genai import errors, types
from mcp.types import Tool

from sentrel.assistant.declarations import to_gemini_schema
from sentrel.assistant.mcp_client import ToolOutcome
from sentrel.assistant.model import (
    ChatMessage,
    ModelBusy,
    ModelFactory,
    ModelSession,
    TextPiece,
    ToolCall,
    ToolCalls,
    TurnEvent,
    Usage,
)
from sentrel.settings import Settings

# Structured content goes to the model only when its JSON is shorter than this.
STRUCTURED_LIMIT = 20000

_BUSY_CODES = {429, 500, 503}
_BUSY_STATUSES = {"RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED"}
_RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
# Transport failures reaching the model: the ones the SDK itself treats as transient.
_UNREACHABLE = (httpx.TimeoutException, httpx.ConnectError)


class StreamingModels(Protocol):
    """The part of ``client.aio.models`` the session uses."""

    async def generate_content_stream(
        self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> AsyncIterator[types.GenerateContentResponse]: ...


def _busy(error: errors.APIError) -> bool:
    return error.code in _BUSY_CODES or error.status in _BUSY_STATUSES


def _retry_after(error: errors.APIError) -> int | None:
    """Seconds to wait, from a ``Retry-After`` header or the body's ``RetryInfo``, if given."""
    headers = getattr(error.response, "headers", None)
    if headers is not None:
        value = headers.get("retry-after")
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    body = error.details
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    details = body.get("details") if isinstance(body, dict) else None
    for item in details if isinstance(details, list) else []:
        if isinstance(item, dict) and item.get("@type") == _RETRY_INFO:
            delay = item.get("retryDelay")
            if isinstance(delay, str) and delay.endswith("s"):
                try:
                    return math.ceil(float(delay[:-1]))
                except ValueError:
                    return None
    return None


def _declaration(tool: Tool) -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name=tool.name,
        description=tool.description,
        parameters=types.Schema.model_validate(to_gemini_schema(tool.inputSchema)),
    )


def _response(outcome: ToolOutcome) -> dict[str, Any]:
    if outcome.is_error:
        return {"error": outcome.text}
    response: dict[str, Any] = {"output": outcome.text}
    structured = outcome.structured
    if structured is not None and len(json.dumps(structured)) < STRUCTURED_LIMIT:
        response["structured"] = structured
    return response


class GeminiSession:
    """One question's conversation with Gemini.

    Call ids are the session's own, ``c1, c2, …``; each function response echoes the id the
    provider gave its call (possibly empty). ``send_results`` takes every call of the turn
    before it, in one list.
    """

    def __init__(
        self,
        models: StreamingModels,
        model: str,
        instruction: str,
        tools: list[Tool],
        thread: list[ChatMessage],
    ) -> None:
        self._models = models
        self._model = model
        self._config = types.GenerateContentConfig(
            system_instruction=instruction,
            tools=[types.Tool(function_declarations=[_declaration(t) for t in tools])]
            if tools
            else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        self._history = [
            types.Content(
                role="user" if message.role == "user" else "model",
                parts=[types.Part(text=message.text)],
            )
            for message in thread
        ]
        self._calls = 0
        self._provider_ids: dict[str, str | None] = {}

    async def turn(self) -> AsyncIterator[TurnEvent]:
        parts: list[types.Part] = []
        usage: types.GenerateContentResponseUsageMetadata | None = None
        try:
            stream = await self._models.generate_content_stream(
                model=self._model, contents=self._history, config=self._config
            )
            async for chunk in stream:
                if chunk.usage_metadata is not None:
                    usage = chunk.usage_metadata
                content = chunk.candidates[0].content if chunk.candidates else None
                streamed = content.parts if content is not None else None
                for part in streamed or []:
                    parts.append(part)
                    if part.text and not part.thought:
                        yield TextPiece(part.text)
        except errors.APIError as error:
            if _busy(error):
                raise ModelBusy(_retry_after(error)) from error
            raise
        except _UNREACHABLE as error:
            raise ModelBusy(None) from error
        if parts:
            self._history.append(types.Content(role="model", parts=parts))
        calls = []
        for part in parts:
            if part.function_call is not None:
                self._calls += 1
                call_id = f"c{self._calls}"
                self._provider_ids[call_id] = part.function_call.id
                calls.append(
                    ToolCall(
                        id=call_id,
                        name=part.function_call.name or "",
                        arguments=dict(part.function_call.args or {}),
                    )
                )
        if calls:
            yield ToolCalls(calls)
        prompt = usage.prompt_token_count if usage is not None else None
        candidates = usage.candidates_token_count if usage is not None else None
        thoughts = usage.thoughts_token_count if usage is not None else None
        yield Usage(input_tokens=prompt or 0, output_tokens=(candidates or 0) + (thoughts or 0))

    async def send_results(self, results: list[tuple[ToolCall, ToolOutcome]]) -> None:
        if not results:
            return
        parts = [
            types.Part(
                function_response=types.FunctionResponse(
                    id=self._provider_ids.pop(call.id),
                    name=call.name,
                    response=_response(outcome),
                )
            )
            for call, outcome in results
        ]
        self._history.append(types.Content(role="user", parts=parts))


@functools.cache
def _client(api_key: str) -> genai.Client:
    """One client per process (per key), made on first use."""
    return genai.Client(api_key=api_key)


async def list_models(api_key: str) -> list[str]:
    """The ids of the models this key can generate content with (for ``assistant smoke``)."""
    try:
        names = [
            (model.name or "").removeprefix("models/")
            async for model in await _client(api_key).aio.models.list()
            if "generateContent" in (model.supported_actions or [])
        ]
    except errors.APIError as error:
        if _busy(error):
            raise ModelBusy(_retry_after(error)) from error
        raise
    return sorted(names)


async def count_tokens(api_key: str, model: str, text: str) -> int:
    """Tokens in ``text`` as plain content; the Gemini API counts no tools or system instruction
    this way, so the smoke check measures the declarations by difference."""
    try:
        counted = await _client(api_key).aio.models.count_tokens(model=model, contents=text)
    except errors.APIError as error:
        if _busy(error):
            raise ModelBusy(_retry_after(error)) from error
        raise
    return counted.total_tokens or 0


def gemini_factory(settings: Settings) -> ModelFactory:
    key = settings.gemini_api_key
    if not key:
        raise ValueError("the Gemini adapter needs gemini_api_key")
    model = settings.assistant_model

    def create(instruction: str, tools: list[Tool], thread: list[ChatMessage]) -> ModelSession:
        return GeminiSession(_client(key).aio.models, model, instruction, tools, thread)

    return create
