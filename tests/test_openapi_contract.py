"""The published API reference (``ui/openapi.json``, rendered by ``docs/api.html``) is a contract:
every operation has a written summary (not FastAPI's title-cased function name), operation ids
are unique and in one case style, no internal route is in it, no description says TODO, and it
names the package's release.
"""

import json
import re
import tomllib
from collections.abc import Iterator
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

import pytest

from sentrel import main
from sentrel.main import create_app

ROOT = Path(__file__).resolve().parent.parent
METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}
SNAKE = re.compile(r"[a-z][a-z0-9_]*")
CAMEL = re.compile(r"[a-z][a-zA-Z0-9]*")

# Every summary opens with one of these verbs, so the reference reads in one voice (health probes
# say "Report ...").
SUMMARY_VERBS = frozenset(
    {
        "Acknowledge",
        "Add",
        "Ask",
        "Change",
        "Clear",
        "Connect",
        "Count",
        "Create",
        "Delete",
        "Ingest",
        "Issue",
        "List",
        "Lock",
        "Point",
        "Push",
        "Re-point",
        "Read",
        "Remove",
        "Rename",
        "Report",
        "Return",
        "Revoke",
        "Send",
        "Shelve",
        "Show",
        "Sign",
        "Unshelve",
    }
)


def _first_word(summary: str) -> str:
    match = re.match(r"[A-Za-z-]+", summary)
    return match.group() if match else ""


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


def _generated_title(path: str, method: str, operation_id: str) -> str | None:
    """The summary FastAPI would write itself: the route function's name, title-cased.

    A default operation id is ``<function name><path with non-word characters as _>_<method>``,
    so the function name is what is left when that suffix is taken off.
    """
    suffix = re.sub(r"\W", "_", path) + "_" + method
    if not operation_id.endswith(suffix) or operation_id == suffix:
        return None
    return operation_id[: -len(suffix)].replace("_", " ").title()


def contract_problems(spec: dict[str, Any]) -> list[str]:
    problems = []
    operations = list(_operations(spec))
    for path, method, operation in operations:
        summary = str(operation.get("summary", "")).strip()
        generated = _generated_title(path, method, operation.get("operationId", ""))
        if not summary:
            problems.append(f"{method.upper()} {path}: no summary")
        elif generated is not None and summary.lower() == generated.lower():
            problems.append(f"{method.upper()} {path}: summary is the function name ({summary!r})")
        elif _first_word(summary) not in SUMMARY_VERBS:
            problems.append(
                f"{method.upper()} {path}: summary does not start with a verb ({summary!r})"
            )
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


def test_the_committed_reference_meets_its_contract() -> None:
    """``docs/api.html`` renders this file, so it is the one people read."""
    assert contract_problems(json.loads((ROOT / "ui" / "openapi.json").read_text())) == []


def test_the_contract_catches_each_kind_of_problem() -> None:
    bad = {
        "paths": {
            "/api/v1/things": {
                "get": {"summary": " ", "operationId": "listThings", "description": "TODO: x"},
                "parameters": [],
            },
            "/api/v1/other": {"get": {"summary": "List other", "operationId": "listThings"}},
            "/internal/thing/run": {"post": {"summary": "Read it", "operationId": "run_thing"}},
            "/api/v1/odd": {"get": {"summary": "The odd one", "operationId": "odd_thing"}},
            "/api/v1/things/{thing_id}": {
                "get": {
                    "summary": "Get Thing",
                    "operationId": "get_thing_api_v1_things__thing_id__get",
                }
            },
        }
    }
    assert contract_problems(bad) == [
        "GET /api/v1/things: no summary",
        "GET /api/v1/odd: summary does not start with a verb ('The odd one')",
        "GET /api/v1/things/{thing_id}: summary is the function name ('Get Thing')",
        "duplicate operation ids: ['listThings']",
        "operation ids mix case styles (or one is empty)",
        "/internal/thing/run: internal route in the schema",
        "paths./api/v1/things.get.description: mentions TODO",
    ]


def test_the_reference_names_the_package_release() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert create_app().openapi()["info"]["version"] == version


def test_a_source_tree_run_without_the_package_installed_still_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_installed(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(main, "version", not_installed)
    assert create_app().openapi()["info"]["version"] == "0.0.0+unknown"
