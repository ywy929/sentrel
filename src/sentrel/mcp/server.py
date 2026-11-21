"""The MCP server: tool registration, the scope-filtered tool list, and the one call wrapper.

Every tool call goes through ``SentrelMCP._call``: it finds the tool, checks the bound
principal holds the tool's scope, validates the arguments, opens a session in the
principal's tenant, runs the handler and renders what it returns. A ``ToolError`` from any
step becomes an error result, never a raised exception.
"""

import inspect
import logging
import time
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ToolAnnotations
from mcp.types import Tool as MCPTool
from pydantic import ValidationError

from sentrel.db.session import tenant_session
from sentrel.identity.principal import Principal
from sentrel.mcp.principal import ScopeDenied, bound_principal, require_scope
from sentrel.mcp.results import ToolError, ToolResult, clip_line, render
from sentrel.mcp.tools import ToolSpec, alarms, hierarchy, telemetry

SCOPE_META = "sentrel/scope"

logger = logging.getLogger("sentrel.mcp")

SERVER_FAULT = "Something went wrong on the server; try again or ask an administrator."

TOOLS: tuple[ToolSpec, ...] = (*hierarchy.TOOLS, *telemetry.TOOLS, *alarms.TOOLS)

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


def _drop_unlisted_tool_warning(record: logging.LogRecord) -> bool:
    """The SDK warns, with the caller's raw tool name, when a call names an unlisted tool."""
    return not str(record.msg).startswith("Tool '%s' not listed")


def _quiet_sdk_logging() -> None:
    """Keep the SDK's per-request INFO lines and its unlisted-tool warning (which carries an
    unclipped caller-supplied name) from reaching any handler. Its other warnings still pass."""
    logging.getLogger("mcp").setLevel(logging.WARNING)
    logging.getLogger("mcp.server.lowlevel.server").addFilter(_drop_unlisted_tool_warning)


def _invalid_arguments(name: str, error: ValidationError) -> ToolError:
    first = error.errors()[0]
    field = ".".join(str(part) for part in first["loc"]) or "arguments"
    return ToolError(
        f"The {field} argument is not valid ({first['msg']}); fix it and call {name} again."
    )


class SentrelMCP(FastMCP[Any]):
    def __init__(self, tools: tuple[ToolSpec, ...]) -> None:
        # FastMCP's constructor calls logging.basicConfig on the root logger; sentrel leaves the
        # root logger to whoever runs it, so undo whatever that added.
        root = logging.getLogger()
        handlers, level = list(root.handlers), root.level
        try:
            super().__init__(
                name="sentrel",
                instructions=INSTRUCTIONS,
                stateless_http=True,
                json_response=True,
                streamable_http_path="/mcp",
                # The HTTP door checks Origin itself, against mcp_allowed_origins.
                transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            )
        finally:
            for handler in [h for h in root.handlers if h not in handlers]:
                root.removeHandler(handler)
                handler.close()
            root.setLevel(level)
        _quiet_sdk_logging()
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
        started = time.perf_counter()
        principal = bound_principal()
        spec = self._specs.get(name)
        outcome = "ok"
        try:
            try:
                reply = render(await self._run(spec, name, principal, arguments))
            except ToolError as error:
                outcome = "denied" if isinstance(error, ScopeDenied) else "tool_error"
                reply = render(error)
        except Exception:
            # Never the exception text: the SDK would hand it to the model as the result.
            outcome = "error"
            logger.error("mcp tool failed", exc_info=True, extra={"tool": spec and spec.name})
            reply = render(ToolError(SERVER_FAULT))
        # Only names and ids: never the arguments or the result.
        principal_id = str(principal.id) if principal is not None else None
        tenant_id = str(principal.tenant_id) if principal is not None else None
        tool_name = spec.name if spec is not None else "unknown"
        ms = round((time.perf_counter() - started) * 1000)
        logger.info(
            "mcp tool call principal=%s tenant=%s tool=%s outcome=%s ms=%d",
            principal_id,
            tenant_id,
            tool_name,
            outcome,
            ms,
            extra={
                "principal": principal_id,
                "tenant": tenant_id,
                "tool": tool_name,
                "outcome": outcome,
                "ms": ms,
            },
        )
        return reply

    async def _run(
        self,
        spec: ToolSpec | None,
        name: str,
        principal: Principal | None,
        arguments: dict[str, Any],
    ) -> ToolResult:
        tool = self._tool_manager.get_tool(name)
        if spec is None or tool is None:
            raise ToolError(
                f"There is no tool named {clip_line(name, 60)}; list the tools to see the "
                "ones this key can call."
            )
        if principal is None or principal.tenant_id is None:
            raise ToolError("This call carries no service key; connect with a key.")
        require_scope(principal, spec.scope)
        model = tool.fn_metadata.arg_model
        try:
            parsed = model.model_validate(tool.fn_metadata.pre_parse_json(arguments))
        except ValidationError as error:
            raise _invalid_arguments(name, error) from None
        async with tenant_session(principal.tenant_id) as db:
            # By parameter name: a camelCase wire name is an alias of the handler's
            # parameter, and the SDK renames a parameter that shadows a BaseModel
            # attribute to ``field_<name>``.
            names = set(inspect.signature(spec.handler).parameters)
            kwargs = {
                (n if n in names else n.removeprefix("field_")): getattr(parsed, n)
                for n in type(parsed).model_fields
            }
            return await spec.handler(db, principal, **kwargs)


def build_server() -> SentrelMCP:
    return SentrelMCP(TOOLS)
