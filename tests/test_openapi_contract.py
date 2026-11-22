"""The published API reference (``ui/openapi.json``, rendered by ``docs/api.html``) is a contract:
every operation is summarised, operation ids are unique and in one case style, no internal route
is in it, no description says TODO, and it names the package's release.
"""

import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sentrel.main import create_app

ROOT = Path(__file__).resolve().parent.parent
METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}
SNAKE = re.compile(r"[a-z][a-z0-9_]*")
CAMEL = re.compile(r"[a-z][a-zA-Z0-9]*")


def _operations(spec: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in METHODS:
                yield path, method, operation


def _texts(node: Any, where: str = "") -> Iterator[tuple[str, str]]:
    """Every ``summary`` and ``description`` string in the document, with where it is."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("summary", "description") and isinstance(value, str):
                yield f"{where}.{key}", value
            else:
                yield from _texts(value, f"{where}.{key}" if where else key)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _texts(value, f"{where}[{i}]")


def contract_problems(spec: dict[str, Any]) -> list[str]:
    problems = []
    operations = list(_operations(spec))
    for path, method, operation in operations:
        if not str(operation.get("summary", "")).strip():
            problems.append(f"{method.upper()} {path}: no summary")
    ids = [operation.get("operationId", "") for _, _, operation in operations]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        problems.append(f"duplicate operation ids: {duplicates}")
    if not (all(SNAKE.fullmatch(i) for i in ids) or all(CAMEL.fullmatch(i) for i in ids)):
        problems.append("operation ids mix case styles (or one is empty)")
    for path in spec["paths"]:
        if path == "/internal" or path.startswith("/internal/") or "/internal/" in path:
            problems.append(f"{path}: internal route in the schema")
    for where, text in _texts(spec):
        if "todo" in text.lower():
            problems.append(f"{where}: mentions TODO")
    return problems


def test_the_api_meets_its_contract() -> None:
    assert contract_problems(create_app().openapi()) == []


def test_the_contract_catches_each_kind_of_problem() -> None:
    bad = {
        "paths": {
            "/api/v1/things": {
                "get": {"summary": " ", "operationId": "listThings", "description": "TODO: x"},
                "parameters": [],
            },
            "/api/v1/other": {"get": {"summary": "Other", "operationId": "listThings"}},
            "/internal/thing/run": {"post": {"summary": "Run", "operationId": "run_thing"}},
        }
    }
    assert contract_problems(bad) == [
        "GET /api/v1/things: no summary",
        "duplicate operation ids: ['listThings']",
        "operation ids mix case styles (or one is empty)",
        "/internal/thing/run: internal route in the schema",
        "paths./api/v1/things.get.description: mentions TODO",
    ]


def test_the_reference_names_the_package_release() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert create_app().openapi()["info"]["version"] == version
