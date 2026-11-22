"""The assistant's MCP client: a real MCP session to the app's own /mcp, in process."""

import uuid

from starlette.types import ASGIApp

from sentrel.assistant.grant import issue_grant
from sentrel.assistant.mcp_client import ToolOutcome, open_tools
from sentrel.identity.principal import ROLE_SCOPES, Principal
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
