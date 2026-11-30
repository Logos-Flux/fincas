"""Which ERP credential a tool call uses.

A stdio server has one caller, so one client built from the environment is
enough (``mcp_adapter._get_client``). A server with many callers must run each
tool call with that caller's own credential: the API then applies the caller's
role, company and audit trail, and the server holds no ERP key of its own
(docs/mcp-single-door.md, step 1).

Two pieces:

- :func:`use_client` makes one client current for the duration of a call. It is
  a context variable, so concurrent calls in one process do not see each
  other's client.
- :class:`ClientPool` keeps one client per credential, so a caller's
  connection and lookup cache are reused across its calls and are never shared
  with another caller. ``ERPClient.lookup_cache`` holds what the API returned
  to *that* caller; two callers with different roles must not read each
  other's copy.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import AsyncIterator, Iterator

import httpx

from .client import DEFAULT_TIMEOUT, ERPAuthError, ERPClient, ERPConfig

_current: ContextVar[ERPClient | None] = ContextVar("erp_assist_current_client", default=None)


def current_client() -> ERPClient | None:
    """The client made current by :func:`use_client`, or ``None`` outside one."""
    return _current.get()


_callers_only: ContextVar[bool] = ContextVar("erp_assist_callers_only", default=False)


def callers_only() -> bool:
    """True where a tool call must not fall back to the process-wide client."""
    return _callers_only.get()


@contextmanager
def require_caller_client() -> Iterator[None]:
    """Forbid the process-wide client for everything started inside the block.

    A server that acts for many callers wraps each request in this. If a tool
    call is then reached without a caller's client having been made current
    (a code path that skipped the lease), it fails instead of quietly using
    the key in the server's own environment, which may be a full-access one.
    Tasks started inside the block inherit the rule.
    """
    token = _callers_only.set(True)
    try:
        yield
    finally:
        _callers_only.reset(token)


_returned: ContextVar[list | None] = ContextVar("erp_assist_returned", default=None)


@contextmanager
def capture_result() -> Iterator[list]:
    """Collect what the tool called inside the block returned, before it is
    turned into text. MCP sends a list as one text block per item, so a
    one-row list and a single record look the same on the wire; a server
    uses this to send the value itself alongside."""
    box: list = []
    token = _returned.set(box)
    try:
        yield box
    finally:
        _returned.reset(token)


def record_result(value: object) -> None:
    box = _returned.get()
    if box is not None:
        box.append(value)


@contextmanager
def use_client(client: ERPClient) -> Iterator[ERPClient]:
    """Run the enclosed tool calls with ``client`` instead of the process-wide one."""
    token = _current.set(client)
    try:
        yield client
    finally:
        _current.reset(token)


class ClientPool:
    """One :class:`ERPClient` per caller credential, least recently used first out.

    Clients are keyed by a digest of the ``Authorization`` value, so the pool
    never holds a credential as a dictionary key or prints one. A client that
    is in use is never closed: eviction skips it, and the pool may briefly
    hold more than ``max_clients`` when every one of them is busy.
    """

    def __init__(
        self,
        base_url: str,
        *,
        max_clients: int = 32,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if max_clients < 1:
            raise ValueError("max_clients must be at least 1")
        self._base_url = base_url.rstrip("/")
        self._max = max_clients
        self._timeout = timeout
        # Shared by every client of the pool; None is httpx's network transport.
        self._transport = transport
        self._clients: OrderedDict[str, ERPClient] = OrderedDict()
        self._in_use: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._clients)

    @staticmethod
    def _key(authorization: str) -> str:
        return hashlib.sha256(authorization.encode()).hexdigest()

    @asynccontextmanager
    async def lease(self, authorization: str, *, holding: str = "") -> AsyncIterator[ERPClient]:
        """The caller's client, made current for the enclosed block.

        ``authorization`` is the caller's whole ``Authorization`` header value.
        It is forwarded unchanged; whether it is any good is the API's answer,
        not this pool's.
        """
        authorization = (authorization or "").strip()
        if not authorization:
            raise ERPAuthError("No credential was presented.")
        # ``holding`` says what the caller may see right now (a digest of its
        # permissions, say). A caller whose rights changed gets a new client,
        # so nothing cached under the old rights is served to it.
        key = self._key(f"{authorization}\n{holding}")
        client = self._clients.get(key)
        if client is None:
            client = ERPClient(
                ERPConfig(
                    base_url=self._base_url, api_key="", timeout=self._timeout, authorization=authorization,
                ),
                transport=self._transport,
            )
            self._clients[key] = client
        self._clients.move_to_end(key)
        self._in_use[key] = self._in_use.get(key, 0) + 1
        try:
            with use_client(client):
                yield client
        finally:
            # .get/.pop: aclose() may have emptied the pool under a running call.
            left = self._in_use.get(key, 1) - 1
            if left > 0:
                self._in_use[key] = left
            else:
                self._in_use.pop(key, None)
            await self._evict()

    async def _evict(self) -> None:
        for key in list(self._clients):
            if len(self._clients) <= self._max:
                return
            if key in self._in_use:
                continue
            # Popped before the await, and tolerant of a concurrent eviction
            # having taken the same key while this one was closing another.
            client = self._clients.pop(key, None)
            if client is not None:
                await client.aclose()

    async def forget(self, authorization: str, *, holding: str = "") -> None:
        """Drop one caller's client and its lookup cache (after a refused credential, say)."""
        key = self._key(f"{(authorization or '').strip()}\n{holding}")
        if key in self._in_use:
            return
        client = self._clients.pop(key, None)
        if client is not None:
            await client.aclose()

    async def aclose(self) -> None:
        clients, self._clients = list(self._clients.values()), OrderedDict()
        for client in clients:
            await client.aclose()
