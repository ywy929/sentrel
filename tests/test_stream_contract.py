"""The assistant stream's event fields and error kinds, written to a file the UI's tests read,
so a change on either side fails a test instead of silently becoming ``failed`` in the UI."""

import json
import os
from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel

from sentrel.assistant.events import ErrorKind, Event

CONTRACT = Path(__file__).resolve().parent.parent / "ui" / "src" / "api" / "stream-contract.json"
REGENERATE = "UPDATE_STREAM_CONTRACT=1 uv run pytest tests/test_stream_contract.py"


def contract() -> dict[str, Any]:
    models: tuple[type[BaseModel], ...] = get_args(get_args(Event)[0])
    events = {
        str(model.model_fields["type"].default): sorted(
            field.alias or name for name, field in model.model_fields.items()
        )
        for model in models
    }
    return {"events": events, "errorKinds": list(get_args(ErrorKind))}


def test_stream_contract_file_matches_the_event_models() -> None:
    expected = json.dumps(contract(), indent=2) + "\n"
    if os.environ.get("UPDATE_STREAM_CONTRACT"):
        CONTRACT.write_text(expected, encoding="utf-8")
    current = CONTRACT.read_text(encoding="utf-8") if CONTRACT.exists() else None
    assert current == expected, f"{CONTRACT.name} is out of date; regenerate with: {REGENERATE}"
