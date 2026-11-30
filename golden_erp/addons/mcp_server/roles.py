"""Roles a deployment can add to ``GOLDEN_ROLES`` for callers of the server."""

from __future__ import annotations

from golden_erp.addons.mcp_server.tools.permissions import TOOL_PERMISSIONS

STAFF_CHAT = "staff-chat"


def staff_chat_role(*, without: tuple[str, ...] = ()) -> dict:
    """The service role for the staff chat: every permission a tool needs.

    In settings::

        GOLDEN_ROLES = [..., staff_chat_role()]

    then ``manage.py create_api_key --name staff-chat --role staff-chat
    --company <company>`` and put the printed key in ``CHAT_MCP_API_KEY``.

    ``without`` names permissions to leave out, for example
    ``("orders.send_order_confirmation", "products.delete_product")``. Every
    tool that needs one of them disappears from the chat. A role is made of
    permissions, not tools: two tools that need the same permission come and
    go together.
    """
    held = {permission for needed in TOOL_PERMISSIONS.values() if needed for permission in needed}
    unknown = set(without) - held
    if unknown:
        raise ValueError(f"staff_chat_role: no tool needs: {', '.join(sorted(unknown))}")
    return {
        "name": STAFF_CHAT, "label": "Staff chat", "kind": "service",
        "permissions": sorted(held - set(without)),
    }
