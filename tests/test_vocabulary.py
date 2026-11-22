"""Each stored vocabulary is written once, and the database check constraints are built from it."""

import ast
import re
from pathlib import Path
from typing import get_args

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.alarms.models import (
    CLEAR_REASONS,
    KINDS,
    OPEN_STATUSES,
    SEVERITIES,
    STATUSES,
    UNCLEARED_STATUSES,
    Kind,
    Severity,
    Status,
)
from sentrel.control.models import COMMAND_STATUSES, COMMAND_TRANSPORTS

SRC = Path(__file__).resolve().parent.parent / "src" / "sentrel"

# Modules outside the MCP package that must import it, because they wire the server in.
MCP_WIRING = {
    "sentrel.main",  # mounts the MCP door on the app
    "sentrel.cli",  # runs the MCP server over stdio
}


def test_tuples_are_the_literals() -> None:
    assert (KINDS, STATUSES, SEVERITIES) == (get_args(Kind), get_args(Status), get_args(Severity))
    assert set(OPEN_STATUSES) < set(UNCLEARED_STATUSES) < set(STATUSES)
    assert set(UNCLEARED_STATUSES) - set(OPEN_STATUSES) == {"shelved"}
    assert "cleared" not in UNCLEARED_STATUSES


async def test_vocabularies_match_the_migrated_check_constraints(
    owner_conn: AsyncConnection,
) -> None:
    for constraint, values in (
        ("ck_alarms_kind", KINDS),
        ("ck_alarms_status", STATUSES),
        ("ck_alarms_severity", SEVERITIES),
        ("ck_alarms_clear_reason", CLEAR_REASONS),
        ("ck_commands_status", COMMAND_STATUSES),
        ("ck_commands_transport", COMMAND_TRANSPORTS),
    ):
        definition = (
            await owner_conn.execute(
                text("select pg_get_constraintdef(oid) from pg_constraint where conname = :name"),
                {"name": constraint},
            )
        ).scalar_one()
        assert re.findall(r"'([a-z_]+)'::text", definition) == list(values), constraint


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_only_the_assistant_and_the_wiring_import_mcp() -> None:
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        module = ".".join(("sentrel", *path.relative_to(SRC).with_suffix("").parts))
        module = module.removesuffix(".__init__")
        if module.startswith(("sentrel.mcp", "sentrel.assistant")) or module in MCP_WIRING:
            continue
        if any(name == "sentrel.mcp" or name.startswith("sentrel.mcp.") for name in _imports(path)):
            offenders.append(module)
    assert offenders == []
