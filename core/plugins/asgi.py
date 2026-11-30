"""Serve plugin ASGI mounts beside Django (``BasePlugin.get_asgi_mounts``).

``config/asgi.py`` passes Django's ASGI application through
:func:`with_plugin_mounts`. With no mounts it gets the same object back, so a
project without such a plugin runs exactly what it ran before this module
existed. With mounts it gets a :class:`MountDispatcher`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


def with_plugin_mounts(django_application: Any) -> Any:
    """Django's application, or a dispatcher when a plugin mounts something.

    Call after ``get_asgi_application()``: that is what loads the plugins.
    """
    from .registry import plugin_registry

    mounts = plugin_registry.get_asgi_mounts()
    if not mounts:
        return django_application
    for prefix, _app in mounts:
        logger.info("Serving a plugin ASGI application at %s", prefix)
    return MountDispatcher(django_application, mounts)


class _Mounted:
    """One mounted application's lifespan, run in a task of its own.

    An application that does not handle the lifespan protocol (it returns or
    raises on the first message) is left alone: it simply has no startup.
    """

    def __init__(self, prefix: str, app: Any, scope: dict) -> None:
        self.prefix = prefix
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._outbox: asyncio.Queue = asyncio.Queue()
        self._task = asyncio.ensure_future(app(dict(scope), self._inbox.get, self._outbox.put))
        self.started = False
        self.stopping = False
        self._reported = False
        self._task.add_done_callback(self._ended)

    def _ended(self, task: "asyncio.Future") -> None:
        """A mount whose lifespan ends while the server runs is broken: say so."""
        if self.started and not self.stopping and not self._reported:
            self._reported = True
            error = None if task.cancelled() else task.exception()
            logger.error(
                "ASGI mount %s stopped while the server is running; it answers 503 until a restart",
                self.prefix, exc_info=error,
            )

    @property
    def dead(self) -> bool:
        return self.started and not self.stopping and self._task.done()

    async def _reply(self) -> dict | None:
        """The application's next lifespan message, or None when it has ended."""
        waiter = asyncio.ensure_future(self._outbox.get())
        await asyncio.wait({waiter, self._task}, return_when=asyncio.FIRST_COMPLETED)
        if waiter.done():
            return waiter.result()
        waiter.cancel()
        return None

    async def startup(self) -> str | None:
        """Start the application. Returns the reason when it refuses to start."""
        await self._inbox.put({"type": "lifespan.startup"})
        reply = await self._reply()
        if reply is None:
            error = None if self._task.cancelled() else self._task.exception()
            if error is not None:
                logger.info("ASGI mount %s has no lifespan (%r)", self.prefix, error)
            return None
        if reply["type"] == "lifespan.startup.failed":
            return reply.get("message") or "startup failed"
        self.started = True
        if self._task.done():  # it ended in the same breath as it reported ready
            self._ended(self._task)
        return None

    async def shutdown(self) -> None:
        self.stopping = True
        if self._task.done():
            return
        await self._inbox.put({"type": "lifespan.shutdown"})
        await self._reply()
        try:
            await self._task
        except Exception:  # noqa: BLE001 - one mount's failure must not block the others
            logger.exception("ASGI mount %s failed while shutting down", self.prefix)


class MountDispatcher:
    """Send a request to the mount whose prefix its path starts with, else to Django."""

    def __init__(self, default: Any, mounts: list[tuple[str, Any]]) -> None:
        self._default = default
        self._mounts = list(mounts)
        self._running: dict[str, _Mounted] = {}

    def _mounted(self, path: str) -> tuple[str, Any] | None:
        for prefix, app in self._mounts:
            if path.startswith(prefix) or path == prefix[:-1]:
                return prefix, app
        return None

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        found = self._mounted(scope.get("path", "")) if scope["type"] in ("http", "websocket") else None
        if found is None:
            await self._default(scope, receive, send)
            return
        prefix, app = found
        running = self._running.get(prefix)
        if running is not None and running.dead and scope["type"] == "http":
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"text/plain"), (b"retry-after", b"30")]})
            await send({"type": "http.response.body", "body": b"This service is not running."})
            return
        await app(scope, receive, send)

    async def _lifespan(self, scope, receive, send) -> None:
        """Run every mount's startup and shutdown. Django itself has none."""
        mounted: list[_Mounted] = []
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                for prefix, app in self._mounts:
                    child = _Mounted(prefix, app, scope)
                    mounted.append(child)
                    self._running[prefix] = child
                    reason = await child.startup()
                    if reason is not None:
                        for started in reversed(mounted):
                            await started.shutdown()
                        await send({
                            "type": "lifespan.startup.failed",
                            "message": f"ASGI mount {prefix}: {reason}",
                        })
                        return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                for child in reversed(mounted):
                    await child.shutdown()
                await send({"type": "lifespan.shutdown.complete"})
                return
