"""Translate the tool library's MCP tool metadata into Anthropic tool schemas.

``golden_erp.addons.mcp_server.tools.mcp_adapter`` registers every tool via
MCPServer's @mcp.tool decorator. The MCP SDK builds a JSON Schema for each
tool's parameters from the function signature; we just need to repack
that into Anthropic's `{name, description, input_schema}` shape.

This module is evaluated once per process (the chat view caches the
result). Adding a tool to the library automatically picks it up
here — no duplication, no sync required.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any


def normalise_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Clean up the MCP SDK-generated JSON Schema for Anthropic.

    The MCP SDK adds `title` fields and an `...Arguments` wrapper title
    that Anthropic doesn't need. We strip them so the schema the model
    sees is the minimum useful subset.
    """
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    cleaned = {k: v for k, v in schema.items() if k != "title"}
    # Recurse into properties to drop their titles too — keeps the
    # schema compact in the model's context.
    props = cleaned.get("properties")
    if isinstance(props, dict):
        cleaned["properties"] = {
            name: ({k: v for k, v in prop.items() if k != "title"}
                   if isinstance(prop, dict) else prop)
            for name, prop in props.items()
        }
    # Anthropic requires `type: object` at the top level.
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


@lru_cache(maxsize=1)
def anthropic_tool_schemas() -> list[dict[str, Any]]:
    """Return the full list of the library's tools as Anthropic schemas.

    Cached for the life of the process. If the tool surface changes
    (only possible at import time, since @mcp.tool is a module-level
    decorator), restart the Django process to pick up new tools.
    """
    # Imported here: with CHAT_TOOLS_VIA_MCP on, the chat never loads the library.
    from golden_erp.addons.mcp_server.tools import mcp_adapter

    tool_manager = mcp_adapter.mcp._tool_manager
    schemas: list[dict[str, Any]] = []
    for tool in tool_manager.list_tools():
        schemas.append(
            {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": normalise_input_schema(tool.parameters or {}),
            }
        )
    return schemas


def tool_names() -> set[str]:
    """Set of all tool names currently registered. Used by the executor to
    validate tool-call requests before dispatching."""
    return {schema["name"] for schema in anthropic_tool_schemas()}
