"""The staff chat as a client of an MCP server.

With ``CHAT_TOOLS_VIA_MCP`` on, the chat no longer imports the tool library.
It lists and calls tools over the Model Context Protocol (streamable HTTP, one
JSON exchange per request), signed in with the key of its own service account.
What the chat can do is then that account's role, decided where every other
assistant's access is decided (docs/mcp-single-door.md, step 4).

This module needs only ``httpx``: the chat must keep working where the ``mcp``
library is not installed, and a different server can stand behind the URL.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
from django.conf import settings

DEFAULT_URL = "http://127.0.0.1:8000/mcp/"
#: How long a tool list is reused. A role change reaches the chat within this.
LIST_TTL_SECONDS = 60.0
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

#: Tests put an ``httpx`` transport here to reach a server in the same process.
transport: httpx.AsyncBaseTransport | None = None

_listed: tuple[float, str, list[dict[str, Any]]] | None = None


class McpUnavailable(Exception):
    """The server could not be reached, or refused the chat's credential."""


def enabled() -> bool:
    return bool(getattr(settings, "CHAT_TOOLS_VIA_MCP", False))


def _url() -> str:
    return getattr(settings, "CHAT_MCP_URL", "") or DEFAULT_URL


def _authorization() -> str:
    key = getattr(settings, "CHAT_MCP_API_KEY", "") or ""
    if not key:
        raise McpUnavailable("CHAT_MCP_API_KEY is not set.")
    return f"Api-Key {key}"


async def _rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """One JSON-RPC exchange. Returns the ``result`` member."""
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    authorization = _authorization()
    timeout = float(getattr(settings, "CHAT_MCP_TIMEOUT", 60))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout) as http:
            response = await http.post(
                _url(), headers={**_HEADERS, "Authorization": authorization}, json=body)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise McpUnavailable(f"The tool server did not answer ({type(exc).__name__}).") from exc
    if response.status_code in (401, 403):
        raise McpUnavailable(f"The tool server refused the chat's credential ({response.status_code}).")
    if response.status_code >= 400:
        raise McpUnavailable(f"The tool server answered {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise McpUnavailable("The tool server sent something that is not JSON.") from exc
    if not isinstance(payload, dict) or "result" not in payload:
        error = payload.get("error") if isinstance(payload, dict) else None
        message = error.get("message") if isinstance(error, dict) else "no result"
        raise McpUnavailable(f"The tool server refused the request: {message}")
    if not isinstance(payload["result"], dict):
        raise McpUnavailable("The tool server sent a result that is not an object.")
    return payload["result"]


async def list_tools() -> list[dict[str, Any]]:
    """The tools the chat's service account can use, as the server lists them:
    ``[{name, description, inputSchema}]``."""
    global _listed
    now = time.monotonic()
    url = _url()
    if _listed and _listed[1] == url and now - _listed[0] < LIST_TTL_SECONDS:
        return _listed[2]
    tools: list[dict[str, Any]] = []
    cursor = None
    for _ in range(50):  # a server that never stops paging does not hang the chat
        result = await _rpc("tools/list", {"cursor": cursor} if cursor else None)
        listed = result.get("tools")
        if isinstance(listed, list):
            tools.extend(t for t in listed if isinstance(t, dict) and t.get("name"))
        cursor = result.get("nextCursor")
        if not cursor:
            break
    _listed = (now, url, tools)
    return tools


def forget_listing() -> None:
    global _listed
    _listed = None


async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
    """Call one tool and return what it returned: a dict, a list, or text."""
    result = await _rpc("tools/call", {"name": name, "arguments": arguments or {}})
    value = _value(result)
    if result.get("isError"):
        # The model reads this and corrects itself, as with an in-process error.
        message = value if isinstance(value, str) else json.dumps(value, default=str)
        return {"error": "ToolError", "message": message}
    return value


def _value(result: dict[str, Any]) -> Any:
    """The tool's own return value out of an MCP ``tools/call`` result.

    ``structuredContent.result`` is the value itself and is used when the
    server sends it (the add-on always does). Text blocks are the fallback:
    they cannot tell a one-item list from a single value.
    """
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and not result.get("isError"):
        return structured["result"] if set(structured) == {"result"} else structured
    texts = [
        block.get("text", "") for block in result.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    if len(texts) == 1:
        return _parsed(texts[0])
    return [_parsed(text) for text in texts] if texts else {}


def _parsed(text: str) -> Any:
    try:
        value = json.loads(text)
    except ValueError:
        return text
    # Only a record or a list is taken as JSON; "123" stays the text it was.
    return value if isinstance(value, (dict, list)) else text
