"""Where the chat gets its tools, and how it calls one.

Two paths, chosen by ``CHAT_TOOLS_VIA_MCP``:

- off (default): the tool library is imported from the MCP server add-on and
  its functions are called in this process, with the key in
  ``GOLDEN_ERP_API_KEY``. Every tool, for every signed-in staff member. It
  needs the ``mcp`` extra; without it the chat has no tools (``chat.W001``).
  These are the only imports of the add-on outside it, and they go when this
  path does.
- on: the chat is a client of an MCP server (``chat/mcp_client.py``), signed in
  as its own service account. The tools are the ones that account's role can
  use. The in-process path stays for one release.

Either way a failure comes back as an ``{error, message}`` envelope the model
can reason about, not an exception that ends the stream.
"""

from __future__ import annotations

from typing import Any

from . import mcp_client
from .llm.tool_schema import normalise_input_schema

#: Tools that only read. A call to any other tool is written to the audit log
#: with the signed-in person (``chat.views``).
READ_PREFIXES = ("list_", "get_", "find_")


class UnknownTool(Exception):
    """Raised when the model emits a tool_use for a name we don't expose."""


def is_read(name: str) -> bool:
    return name.startswith(READ_PREFIXES)


async def tool_schemas() -> list[dict[str, Any]]:
    """The tools to offer the model: ``[{name, description, input_schema}]``."""
    if not mcp_client.enabled():
        from .llm.tool_schema import anthropic_tool_schemas

        try:
            return anthropic_tool_schemas()
        except ImportError:
            # The ``mcp`` extra is not installed: the chat talks, without tools.
            return []
    try:
        listed = await mcp_client.list_tools()
    except mcp_client.McpUnavailable:
        # The turn goes on without tools; the model can still talk.
        return []
    return [
        {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "input_schema": normalise_input_schema(tool.get("inputSchema") or {}),
        }
        for tool in listed
    ]


async def execute_tool_call(name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool by name and return what it returned.

    ``arguments`` is passed straight through: the tool library validates
    writable-field names and guards confirm-required deletes, and the API
    decides what the caller may do.
    """
    if mcp_client.enabled():
        try:
            if name not in {tool["name"] for tool in await mcp_client.list_tools()}:
                raise UnknownTool(f"Unknown tool: {name}")
            return await mcp_client.call_tool(name, arguments)
        except mcp_client.McpUnavailable as exc:
            return {"error": "ToolServerUnavailable", "message": str(exc)}

    from .llm.tool_schema import tool_names

    try:
        from golden_erp.addons.mcp_server.tools import mcp_adapter

        known = tool_names()
    except ImportError as exc:
        raise UnknownTool(f"Unknown tool: {name}") from exc
    if name not in known:
        raise UnknownTool(f"Unknown tool: {name}")

    tool_fn = getattr(mcp_adapter, name)
    try:
        return await tool_fn(**arguments)
    except TypeError as exc:
        # Bad arguments (wrong shape, missing required, etc.). Return
        # as an error envelope so the model can self-correct without
        # the whole stream aborting.
        return {
            "error": "BadArguments",
            "message": f"Tool {name} rejected arguments: {exc}",
        }
