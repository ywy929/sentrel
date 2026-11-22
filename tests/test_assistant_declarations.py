"""The declaration converter: MCP input schemas into the subset Gemini accepts."""

import copy
import json
import uuid
from typing import Any

import pytest
from google.genai import types

from sentrel.assistant.declarations import UnsupportedSchema, to_gemini_schema
from sentrel.identity.principal import SERVICE_SCOPES, Principal
from sentrel.mcp.principal import bind_principal
from sentrel.mcp.server import build_server

FORBIDDEN_KEYS = {"$ref", "$defs", "definitions", "anyOf", "oneOf", "allOf", "const"}


def _keys_and_formats(node: Any) -> tuple[set[str], set[str]]:
    keys: set[str] = set()
    formats: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for child in value.values():
                    k, f = _keys_and_formats(child)
                    keys |= k
                    formats |= f
                continue
            keys.add(key)
            if key == "format":
                formats.add(value)
            k, f = _keys_and_formats(value)
            keys |= k
            formats |= f
    elif isinstance(node, list):
        for item in node:
            k, f = _keys_and_formats(item)
            keys |= k
            formats |= f
    return keys, formats


async def test_converter_accepts_every_real_tool_schema() -> None:
    everything = Principal(
        kind="service",
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        scopes=SERVICE_SCOPES,
        platform_admin=False,
    )
    with bind_principal(everything):
        tools = await build_server().list_tools()
    assert len(tools) == 8
    for tool in tools:
        converted = to_gemini_schema(tool.inputSchema)
        keys, formats = _keys_and_formats(converted)
        assert not keys & FORBIDDEN_KEYS, tool.name
        assert formats <= {"date-time"}, tool.name
        assert converted["type"] == "object", tool.name
        assert set(converted.get("properties", {})) == set(tool.inputSchema["properties"])
        types.Schema.model_validate(converted)  # the SDK's model forbids unknown keys


async def test_converter_nullable_union_and_ref_inline() -> None:
    schema = {
        "type": "object",
        "title": "Args",
        "$defs": {
            "Window": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "format": "date-time", "title": "From"},
                    "days": {"type": "integer", "minimum": 1, "maximum": 31},
                },
                "required": ["from"],
            },
        },
        "properties": {
            "cursor": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": "Next page.",
            },
            "state": {
                "anyOf": [{"enum": ["open", "cleared"], "type": "string"}, {"type": "null"}],
                "description": "Which alarms.",
            },
            "window": {"$ref": "#/$defs/Window"},
            "ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "minItems": 1,
                "maxItems": 5,
            },
        },
        "required": ["window"],
    }
    assert to_gemini_schema(schema) == {
        "type": "object",
        "properties": {
            "cursor": {"type": "string", "nullable": True, "description": "Next page."},
            "state": {
                "type": "string",
                "enum": ["open", "cleared"],
                "nullable": True,
                "description": "Which alarms.",
            },
            "window": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "format": "date-time"},
                    "days": {"type": "integer", "minimum": 1, "maximum": 31},
                },
                "required": ["from"],
            },
            "ids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 5,
            },
        },
        "required": ["window"],
    }


def test_converter_does_not_mutate_input() -> None:
    schema = {
        "type": "object",
        "$defs": {"Id": {"type": "string", "format": "uuid"}},
        "properties": {
            "a": {"anyOf": [{"$ref": "#/$defs/Id"}, {"type": "null"}], "description": "A."},
            "b": {"type": "array", "items": {"$ref": "#/$defs/Id"}},
        },
    }
    before = copy.deepcopy(schema)
    converted = to_gemini_schema(schema)
    assert schema == before
    converted["properties"]["a"]["description"] = "changed"
    assert schema == before
    json.dumps(converted)


@pytest.mark.parametrize(
    ("schema", "path"),
    [
        (
            {
                "type": "object",
                "properties": {"x": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
            },
            "$.properties.x.anyOf",
        ),
        (
            {"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}]}}},
            "$.properties.x.oneOf",
        ),
        ({"type": "object", "properties": {"x": {"const": "a"}}}, "$.properties.x.const"),
        (
            {"type": "object", "properties": {"x": {"$ref": "#/$defs/Missing"}}},
            "$.properties.x.$ref",
        ),
        (
            {"type": "object", "properties": {"x": {"type": "array", "items": {}}}},
            "$.properties.x.items",
        ),
        (
            {"type": "object", "properties": {"x": {"type": "integer", "enum": [1, 2]}}},
            "$.properties.x.enum",
        ),
        (
            {
                "type": "object",
                "$defs": {
                    "Node": {"type": "object", "properties": {"n": {"$ref": "#/$defs/Node"}}}
                },
                "properties": {"x": {"$ref": "#/$defs/Node"}},
            },
            "$.properties.x.properties.n.$ref",
        ),
    ],
)
def test_converter_unsupported_raises_with_path(schema: dict[str, Any], path: str) -> None:
    with pytest.raises(UnsupportedSchema) as raised:
        to_gemini_schema(schema)
    assert raised.value.path == path
    assert path in str(raised.value)
