"""``ui/openapi.json`` is the UI's typed contract: it must match the app's own schema."""

import json
from pathlib import Path

from typer.testing import CliRunner

from sentrel.cli import app as cli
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
