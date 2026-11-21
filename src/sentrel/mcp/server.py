"""The MCP server: tool registration, the scope-filtered tool list, and the one call wrapper.

Every tool call goes through ``SentrelMCP._call``: it finds the tool, checks the bound
principal holds the tool's scope, validates the arguments, opens a session in the
principal's tenant, runs the handler and renders what it returns. A ``ToolError`` from any
step becomes an error result, never a raised exception.
"""

import inspect
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ToolAnnotations
from mcp.types import Tool as MCPTool
from pydantic import ValidationError

from sentrel.db.session import tenant_session
from sentrel.mcp.principal import bound_principal, require_scope
from sentrel.mcp.results import ToolError, ToolResult, clip_line, render
from sentrel.mcp.tools import ToolSpec, hierarchy

SCOPE_META = "sentrel/scope"

TOOLS: tuple[ToolSpec, ...] = (*hierarchy.TOOLS,)

INSTRUCTIONS = (
    "Read-only access to one tenant's cold-chain sites, zones, devices, readings and alarms; "
    "nothing here changes anything. Start with site_overview for a site's state, or "
    "list_sites to find a site. Each device's liveness is reporting (heard from within its "
    "expected interval), silent (overdue) or unknown (its type sets no expected interval). "
    "Readings are keyed by dotted channel keys such as air.temperature or door.open. Every "
    "time, in arguments and results, is UTC ISO 8601; each result carries serverNow."
)

_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _signature_of(spec: ToolSpec) -> Any:
    """A stand-in carrying the tool's parameters and output model, for the SDK to derive the
    input and output schemas from. Calls never reach it: ``SentrelMCP._call`` validates the
    arguments against the derived model and runs the handler itself."""
    handler = inspect.signature(spec.handler, eval_str=True)
    arguments = list(handler.parameters.values())[2:]  # after db and principal

    async def stand_in(**_: Any) -> CallToolResult:
        raise NotImplementedError

    stand_in.__signature__ = handler.replace(  # type: ignore[attr-defined]
        parameters=arguments, return_annotation=Annotated[CallToolResult, spec.output]
    )
    stand_in.__name__ = spec.name
    return stand_in


def _invalid_arguments(name: str, error: ValidationError) -> ToolError:
    first = error.errors()[0]
    field = ".".join(str(part) for part in first["loc"]) or "arguments"
    return ToolError(
        f"The {field} argument is not valid ({first['msg']}); fix it and call {name} again."
    )


class SentrelMCP(FastMCP[Any]):
    def __init__(self, tools: tuple[ToolSpec, ...]) -> None:
        super().__init__(
            name="sentrel",
            instructions=INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
            streamable_http_path="/mcp",
            # The HTTP door checks Origin itself, against mcp_allowed_origins.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self._specs: dict[str, ToolSpec] = {}
        for spec in tools:
            self.add_tool(
                _signature_of(spec),
                name=spec.name,
                title=spec.title,
                description=spec.description,
                annotations=ToolAnnotations(title=spec.title, **_READ_ONLY),
                meta={SCOPE_META: spec.scope},
                structured_output=True,
            )
            self._specs[spec.name] = spec
        # Replace FastMCP's call handler with the wrapper.
        self._mcp_server.call_tool(validate_input=False)(self._call)

    async def list_tools(self) -> list[MCPTool]:
        """Only the tools the bound principal's scopes reach."""
        principal = bound_principal()
        scopes = principal.scopes if principal is not None else frozenset()
        return [t for t in await super().list_tools() if (t.meta or {}).get(SCOPE_META) in scopes]

    async def _call(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        result: ToolResult | ToolError
        try:
            spec = self._specs.get(name)
            tool = self._tool_manager.get_tool(name)
            if spec is None or tool is None:
                raise ToolError(
                    f"There is no tool named {clip_line(name, 60)}; list the tools to see the "
                    "ones this key can call."
                )
            principal = bound_principal()
            if principal is None or principal.tenant_id is None:
                raise ToolError("This call carries no service key; connect with a key.")
            require_scope(principal, spec.scope)
            model = tool.fn_metadata.arg_model
            try:
                parsed = model.model_validate(tool.fn_metadata.pre_parse_json(arguments))
            except ValidationError as error:
                raise _invalid_arguments(name, error) from None
            async with tenant_session(principal.tenant_id) as db:
                result = await spec.handler(db, principal, **parsed.model_dump_one_level())
        except ToolError as error:
            result = error
        return render(result)


def build_server() -> SentrelMCP:
    return SentrelMCP(TOOLS)
