"""The ASGI application the add-on mounts at ``/mcp/``.

Three layers, outermost first:

1. :class:`AuthenticatedApp` resolves the caller before the MCP library sees
   the request. No credential, or a bad one, never reaches it.
2. The MCP library's streamable HTTP application (stateless, JSON responses).
   It speaks the protocol; nothing here reimplements it.
3. :class:`CallerMiddleware`, inside the library, per message: ``tools/list``
   is cut down to what the caller's roles can use, and ``tools/call`` runs
   with an API client that carries the caller's own credential.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.conf import settings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST
from pydantic import BaseModel

from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.core import ClientPool, capture_result, require_caller_client
from golden_erp.addons.mcp_server.tools.permissions import tools_visible_to

from .auth import Caller, Refused, authenticate
from .plugin import MOUNT

logger = logging.getLogger(__name__)

#: Where the authenticated caller rides on the ASGI scope.
CALLER_KEY = "fincas.mcp.caller"
DEFAULT_API_BASE_URL = "http://127.0.0.1:8000"


def _caller(ctx: Any) -> Caller | None:
    scope = getattr(getattr(ctx, "request", None), "scope", None)
    caller = scope.get(CALLER_KEY) if isinstance(scope, dict) else None
    return caller if isinstance(caller, Caller) else None


class CallerMiddleware:
    """Apply the caller's identity to every MCP message.

    Fail-closed: a message with no authenticated caller on its request is
    refused, whatever the method. That cannot happen through
    :class:`AuthenticatedApp`; it would mean the server was mounted without it.
    """

    def __init__(self, pool: ClientPool) -> None:
        self._pool = pool

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        caller = _caller(ctx)
        if caller is None:
            raise MCPError(INVALID_REQUEST, "Not authenticated.")
        if ctx.method == "tools/list":
            return _only(await call_next(ctx), tools_visible_to(caller.permissions))
        if ctx.method == "tools/call":
            name = (ctx.params or {}).get("name")
            if not isinstance(name, str) or name not in tools_visible_to(caller.permissions):
                # The answer an unregistered name gets from the library.
                return {
                    "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                    "isError": True,
                }
            # lease() makes the caller's client the current one for the call.
            async with self._pool.lease(caller.authorization, holding=caller.holding):
                with capture_result() as returned:
                    result = await call_next(ctx)
            return _with_value(result, returned)
        return await call_next(ctx)


def _with_value(result: Any, returned: list) -> Any:
    """Add the tool's own return value to a ``tools/call`` result.

    The text form sends a list as one block per item, so ``[row]`` reads as
    ``row`` and ``[]`` as nothing. ``structuredContent.result`` is the value
    as the tool returned it. The text blocks are left as they were.
    """
    if not returned or not isinstance(result, dict) or result.get("isError"):
        return result
    if result.get("structuredContent") is not None:
        return result
    try:
        value = json.loads(json.dumps(returned[-1], default=str))
    except (TypeError, ValueError):
        return result
    return {**result, "structuredContent": {"result": value}}


def _only(result: Any, visible: set[str]) -> Any:
    """A ``tools/list`` result without the tools the caller cannot use."""
    if isinstance(result, BaseModel):
        tools = [tool for tool in getattr(result, "tools", []) if tool.name in visible]
        return result.model_copy(update={"tools": tools})
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        return {**result, "tools": [t for t in result["tools"] if t.get("name") in visible]}
    return result


class AuthenticatedApp:
    """Refuse a request that carries no valid ERP credential; mark the rest."""

    def __init__(self, inner: Any, pool: ClientPool) -> None:
        self._inner = inner
        self._pool = pool

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            try:
                await self._inner(scope, receive, send)
            finally:
                await self._pool.aclose()
            return
        if scope["type"] != "http":
            return
        if scope.get("method") != "POST":
            # Stateless and JSON-only: there is no stream to open with GET and
            # no session to end with DELETE.
            await _respond(send, 405, {"detail": "Use POST."}, [(b"allow", b"POST")])
            return
        headers = dict(scope.get("headers") or [])
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        client = scope.get("client") or ("", 0)
        try:
            # A thread for this request, as Django gives each of its own.
            # Without the context every sign-in in the worker would queue on
            # one shared thread behind the slowest database call.
            async with ThreadSensitiveContext():
                caller = await sync_to_async(authenticate)(authorization, scope.get("path", MOUNT), client[0])
        except Refused as refused:
            extra = [(b"www-authenticate", b"Api-Key")] if refused.status == 401 else []
            await _respond(send, refused.status, {"detail": refused.message}, extra)
            return
        scope = dict(scope)
        scope[CALLER_KEY] = caller
        # From here on a tool call may only use a caller's client. Without
        # this, a call that slipped past CallerMiddleware would run with the
        # key in this server's own environment.
        with require_caller_client():
            await self._inner(scope, receive, send)


async def _respond(send, status: int, payload: dict, extra_headers: list | None = None) -> None:
    body = json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra_headers or [])})
    await send({"type": "http.response.body", "body": body})


def build_app(*, pool: ClientPool | None = None) -> AuthenticatedApp:
    """The application to mount. ``pool`` is for tests."""
    if pool is None:
        pool = ClientPool(
            getattr(settings, "MCP_SERVER_API_BASE_URL", None)
            or os.environ.get("GOLDEN_ERP_BASE")  # what the staff chat already uses
            or DEFAULT_API_BASE_URL,
            max_clients=int(getattr(settings, "MCP_SERVER_MAX_CLIENTS", 32)),
        )
    server = mcp_adapter.mcp
    # One caller middleware, whichever pool the latest build uses.
    server.middleware[:] = [m for m in server.middleware if not isinstance(m, CallerMiddleware)]
    server.middleware.insert(0, CallerMiddleware(pool))
    inner = server.streamable_http_app(
        streamable_http_path=MOUNT,
        json_response=True,
        stateless_http=True,
        # Host and Origin checks defend a server that trusts the browser's
        # ambient credentials. This one accepts only an explicit ERP
        # credential in the Authorization header and sends no CORS headers,
        # so a page in a browser has nothing to ride on. The public host is
        # the reverse proxy's business, as for the rest of the ERP.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return AuthenticatedApp(inner, pool)
