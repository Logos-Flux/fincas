"""Plugin glue: mounts the MCP server at ``/mcp/`` when enabled."""

from __future__ import annotations

from typing import Any, Dict

from core.plugins.base import BasePlugin

MOUNT = "/mcp/"


class McpServerPlugin(BasePlugin):
    name = "mcp_server"
    verbose_name = "MCP server"
    version = "0.1.0"
    author = "Fincas"
    description = (
        "Serves the assistant tools over the Model Context Protocol at /mcp/. "
        "Callers sign in with their own ERP credential."
    )

    def get_asgi_mounts(self) -> Dict[str, Any]:
        # Imported here: the MCP library is loaded only where the add-on is on.
        from .server import build_app

        return {MOUNT: build_app()}
