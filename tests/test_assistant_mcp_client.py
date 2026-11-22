"""The assistant's MCP client: a real MCP session to the app's own /mcp, in process."""

import asyncio
import uuid

import pytest
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData, Tool
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.assistant.mcp_client import McpSessionLost, McpTools, ToolOutcome, open_tools
from sentrel.identity.principal import ROLE_SCOPES, Principal
from sentrel.mcp.grant import decode_grant, issue_grant
from sentrel.settings import Settings
from tests.factories import make_site, make_tenant, make_user

ALL_TOOLS = {
    "list_sites",
    "site_overview",
    "list_zones",
    "find_devices",
    "get_device",
    "latest_readings",
    "reading_history",
    "list_alarms",
}


async def _grant(
    settings: Settings, role: str = "admin", scopes: frozenset[str] | None = None
) -> str:
    tenant = await make_tenant("acme")
    await make_site(tenant, "depot-north", "Depot North")
    user = await make_user(f"{role}@acme.example", tenant=tenant, role=role)
    principal = Principal(
        kind="user",
        id=user.id,
        tenant_id=tenant.id,
        scopes=scopes if scopes is not None else ROLE_SCOPES[role],
        platform_admin=False,
    )
    return issue_grant(principal, settings)


async def test_open_tools_lists_eight_tools_for_admin_grant(
    door: ASGIApp, test_settings: Settings
) -> None:
    grant = await _grant(test_settings)
    async with open_tools(grant, test_settings, door) as tools:
        assert {tool.name for tool in tools.tools} == ALL_TOOLS


async def test_viewer_without_alarms_read_gets_no_list_alarms(
    door: ASGIApp, test_settings: Settings
) -> None:
    grant = await _grant(
        test_settings, "viewer", scopes=frozenset({"hierarchy:read", "telemetry:read"})
    )
    async with open_tools(grant, test_settings, door) as tools:
        names = {tool.name for tool in tools.tools}
        assert "list_alarms" not in names
        assert names == ALL_TOOLS - {"list_alarms"}
        refused = await tools.call("list_alarms", {})
        assert refused.is_error is True and refused.structured is None


async def test_call_returns_text_and_structured(door: ASGIApp, test_settings: Settings) -> None:
    grant = await _grant(test_settings, "viewer")
    async with open_tools(grant, test_settings, door) as tools:
        outcome = await tools.call("list_sites", {})
    assert isinstance(outcome, ToolOutcome)
    assert outcome.is_error is False
    assert "Depot North" in outcome.text
    assert outcome.structured is not None
    assert [site["slug"] for site in outcome.structured["sites"]] == ["depot-north"]


async def test_unknown_tool_is_error_outcome_not_raise(
    door: ASGIApp, test_settings: Settings
) -> None:
    grant = await _grant(test_settings)
    async with open_tools(grant, test_settings, door) as tools:
        outcome = await tools.call("drop_everything", {})
        assert outcome.is_error is True
        assert outcome.structured is None
        assert outcome.text.startswith("No tool named drop_everything; use one of: ")
        assert "list_sites" in outcome.text
        # The session is still usable afterwards.
        assert (await tools.call("list_sites", {})).is_error is False
        # A bad argument is the server's own error result, not a raise.
        bad = await tools.call("get_device", {"deviceId": str(uuid.uuid4()), "nope": 1})
        assert bad.is_error is True


class _Session:
    """A stand-in session whose call_tool raises what it is given."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def call_tool(self, name: str, arguments: dict[str, object]) -> object:
        raise self.error


def _tools_raising(error: Exception) -> McpTools:
    tool = Tool(name="list_sites", inputSchema={"type": "object"})
    return McpTools(_Session(error), [tool])  # type: ignore[arg-type]


async def test_mcp_error_outcome_carries_its_message_on_one_bounded_line() -> None:
    message = "Invalid params: limit must be at most 100\nsecond line " + "x" * 400
    tools = _tools_raising(McpError(ErrorData(code=-32602, message=message)))
    outcome = await tools.call("list_sites", {})
    assert outcome.is_error is True and outcome.structured is None
    assert "Invalid params: limit must be at most 100 second line" in outcome.text
    assert "\n" not in outcome.text
    assert len(outcome.text) <= 400


async def test_output_schema_failure_is_error_outcome_not_raise() -> None:
    tools = _tools_raising(RuntimeError("Invalid structured content returned by tool list_sites"))
    outcome = await tools.call("list_sites", {})
    assert outcome.is_error is True and outcome.structured is None
    assert "list_sites" in outcome.text
    assert "Invalid structured content" not in outcome.text


async def test_mid_session_429_raises_session_lost_promptly(
    door: ASGIApp, test_settings: Settings, owner_conn: AsyncConnection
) -> None:
    grant = await _grant(test_settings)
    claims = decode_grant(grant, test_settings)
    assert claims is not None
    async with asyncio.timeout(15):
        with pytest.raises(McpSessionLost) as lost:
            async with open_tools(grant, test_settings, door) as tools:
                assert (await tools.call("list_sites", {})).is_error is False
                # Fill this minute and the next, so a minute boundary mid-test changes nothing.
                await owner_conn.execute(
                    text(
                        "insert into rate_counters "
                        "(tenant_id, principal_id, purpose, minute, count) "
                        "select :t, :p, 'mcp', "
                        "date_trunc('minute', now()) + m * interval '1 minute', 120 "
                        "from generate_series(0, 1) m "
                        "on conflict (tenant_id, principal_id, purpose, minute) "
                        "do update set count = 120"
                    ),
                    {"t": claims.tenant_id, "p": claims.id},
                )
                await tools.call("list_sites", {})
                pytest.fail("the session should be lost")
    assert lost.value.status == 429
