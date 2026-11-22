"""Tool input schemas, as JSON Schema, converted to the subset Gemini declarations accept.

``$ref`` is inlined, ``anyOf [X, null]`` becomes ``X`` with ``nullable: true``, and only
``type``, ``properties``, ``required``, ``items``, ``enum``, ``description``, ``nullable``,
``minimum``, ``maximum``, ``minItems``, ``maxItems`` and a ``date-time`` ``format`` are
kept. Other keys, constraints such as ``maxLength`` or ``pattern`` among them, are dropped
(the tool still validates its arguments). Constructs that change a value's shape (``oneOf``,
``allOf``, ``not``, ``const``, an ``anyOf`` that is not ``[X, null]``) raise
``UnsupportedSchema``.
"""

from typing import Any

_TYPES = {"string", "number", "integer", "boolean", "array", "object"}
_UNEXPRESSED = ("oneOf", "allOf", "not", "const")
_COPIED = ("minimum", "maximum", "minItems", "maxItems")


class UnsupportedSchema(ValueError):
    def __init__(self, path: str) -> None:
        super().__init__(f"cannot express the schema at {path} as a Gemini declaration")
        self.path = path


def to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """A new schema; ``schema`` is never changed."""
    return _convert(schema, schema, "$", ())


def _resolve(root: dict[str, Any], ref: str) -> Any:
    for prefix in ("#/$defs/", "#/definitions/"):
        if ref.startswith(prefix):
            return root.get(prefix[2:-1], {}).get(ref[len(prefix) :])
    return None


def _is_null(option: Any) -> bool:
    return isinstance(option, dict) and option.get("type") == "null"


def _convert(node: Any, root: dict[str, Any], path: str, refs: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(node, dict):
        raise UnsupportedSchema(path)
    if "$ref" in node:
        ref = node["$ref"]
        target = _resolve(root, ref) if isinstance(ref, str) else None
        if ref in refs or not isinstance(target, dict):
            raise UnsupportedSchema(f"{path}.$ref")
        siblings = {key: value for key, value in node.items() if key != "$ref"}
        return _convert({**target, **siblings}, root, path, (*refs, ref))
    for key in _UNEXPRESSED:
        if key in node:
            raise UnsupportedSchema(f"{path}.{key}")
    if "anyOf" in node:
        options = node["anyOf"]
        others = [i for i, option in enumerate(options) if not _is_null(option)]
        if len(options) != 2 or len(others) != 1:
            raise UnsupportedSchema(f"{path}.anyOf")
        index = others[0]
        out = _convert(options[index], root, f"{path}.anyOf[{index}]", refs)
        out["nullable"] = True
        if isinstance(node.get("description"), str):
            out["description"] = node["description"]
        return out

    kind = node.get("type")
    nullable = node.get("nullable") is True
    if isinstance(kind, list):
        named = [t for t in kind if t != "null"]
        if len(named) != 1 or len(kind) != 2:
            raise UnsupportedSchema(f"{path}.type")
        kind, nullable = named[0], True
    if kind is None:
        raise UnsupportedSchema(path)
    if kind not in _TYPES:
        raise UnsupportedSchema(f"{path}.type")

    out = {"type": kind}
    if isinstance(node.get("description"), str):
        out["description"] = node["description"]
    if "enum" in node:
        enum = node["enum"]
        if kind != "string" or not all(isinstance(value, str) for value in enum):
            raise UnsupportedSchema(f"{path}.enum")
        out["enum"] = list(enum)
    if node.get("format") == "date-time":
        out["format"] = "date-time"
    for key in _COPIED:
        if key in node:
            out[key] = node[key]
    if nullable:
        out["nullable"] = True
    if kind == "object":
        properties = node.get("properties", {})
        if properties:
            out["properties"] = {
                name: _convert(sub, root, f"{path}.properties.{name}", refs)
                for name, sub in properties.items()
            }
        if node.get("required"):
            out["required"] = list(node["required"])
    if kind == "array":
        if "items" not in node:
            raise UnsupportedSchema(f"{path}.items")
        out["items"] = _convert(node["items"], root, f"{path}.items", refs)
    return out
