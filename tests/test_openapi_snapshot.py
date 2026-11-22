"""``ui/openapi.json`` is the UI's typed contract: it must match the app's own schema."""

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from sentrel.alarms.models import CLEAR_REASONS, KINDS, SEVERITIES, STATUSES
from sentrel.cli import app as cli
from sentrel.control.models import COMMAND_STATUSES, COMMAND_TRANSPORTS
from sentrel.main import create_app

SNAPSHOT = Path(__file__).resolve().parent.parent / "ui" / "openapi.json"


def _serialised() -> str:
    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"


def test_openapi_snapshot_current() -> None:
    assert SNAPSHOT.read_text() == _serialised(), (
        "ui/openapi.json is out of date; run `uv run sentrel openapi > ui/openapi.json`"
    )


def test_openapi_command_prints_the_snapshot_serialisation() -> None:
    result = CliRunner().invoke(cli, ["openapi"])
    assert result.exit_code == 0
    assert result.output == _serialised()


def _enum(schema: dict[str, Any]) -> list[str] | None:
    """The values of an enum property, nullable or not."""
    for branch in schema.get("anyOf", [schema]):
        if "enum" in branch:
            return list(branch["enum"])
    return None


def test_vocabulary_response_fields_are_enums() -> None:
    schemas = create_app().openapi()["components"]["schemas"]
    for model, field, values in (
        ("AlarmOut", "kind", KINDS),
        ("AlarmOut", "severity", SEVERITIES),
        ("AlarmOut", "status", STATUSES),
        ("AlarmOut", "clearReason", CLEAR_REASONS),
        ("AlarmStatus", "severity", SEVERITIES),
        ("CommandOut", "transport", COMMAND_TRANSPORTS),
        ("CommandOut", "status", COMMAND_STATUSES),
    ):
        assert _enum(schemas[model]["properties"][field]) == list(values), (model, field)
