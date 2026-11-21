"""The MCP server: read-only tools over one tenant's sites, devices, readings and alarms.

``server`` registers the tools and holds the one call wrapper every call goes through;
``http`` is the streamable HTTP door mounted at ``/mcp``.
"""
