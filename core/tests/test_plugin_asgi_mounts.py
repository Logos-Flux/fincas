"""Plugin ASGI mounts (``BasePlugin.get_asgi_mounts``, core/plugins/asgi.py)."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from core.plugins import plugin_registry
from core.plugins.asgi import MountDispatcher, with_plugin_mounts
from core.plugins.base import BasePlugin

REPO = Path(__file__).resolve().parents[2]


def _recorder(log, name, *, lifespan=True, fail_startup=False):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            if not lifespan:
                raise RuntimeError("no lifespan here")
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    if fail_startup:
                        await send({"type": "lifespan.startup.failed", "message": "nope"})
                        return
                    log.append(f"{name} up")
                    await send({"type": "lifespan.startup.complete"})
                else:
                    log.append(f"{name} down")
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        log.append(f"{name} {scope['path']}")
    return app


def _mount_plugin(mounts, plugin_name="mounter"):
    class Mounter(BasePlugin):
        name = plugin_name

        def get_asgi_mounts(self):
            return mounts

    return Mounter


async def _lifespan(app):
    inbox, sent = asyncio.Queue(), []

    async def send(message):
        sent.append(message["type"])

    await inbox.put({"type": "lifespan.startup"})
    await inbox.put({"type": "lifespan.shutdown"})
    await app({"type": "lifespan"}, inbox.get, send)
    return sent


class DispatcherTests(SimpleTestCase):
    def test_routes_by_prefix_and_leaves_the_rest_to_django(self):
        log = []
        app = MountDispatcher(_recorder(log, "django"), [("/mcp/", _recorder(log, "mount"))])
        for path in ("/mcp/", "/mcp", "/mcp/x", "/mcpx", "/api/v1/mcp/", "/"):
            asyncio.run(app({"type": "http", "path": path}, None, None))
        self.assertEqual(log, ["mount /mcp/", "mount /mcp", "mount /mcp/x",
                               "django /mcpx", "django /api/v1/mcp/", "django /"])

    def test_runs_each_mounts_startup_and_shutdown(self):
        log = []
        app = MountDispatcher(_recorder(log, "django"), [
            ("/a/", _recorder(log, "a")), ("/b/", _recorder(log, "b"))])
        sent = asyncio.run(_lifespan(app))
        self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])
        self.assertEqual(log, ["a up", "b up", "b down", "a down"])

    def test_a_mount_without_lifespan_does_not_stop_the_server(self):
        log = []
        app = MountDispatcher(_recorder(log, "django"), [
            ("/a/", _recorder(log, "a", lifespan=False)), ("/b/", _recorder(log, "b"))])
        sent = asyncio.run(_lifespan(app))
        self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])
        self.assertEqual(log, ["b up", "b down"])

    def test_a_mount_that_refuses_to_start_fails_startup_and_stops_the_others(self):
        log = []
        app = MountDispatcher(_recorder(log, "django"), [
            ("/a/", _recorder(log, "a")), ("/b/", _recorder(log, "b", fail_startup=True))])
        sent = asyncio.run(_lifespan(app))
        self.assertEqual(sent, ["lifespan.startup.failed"])
        self.assertEqual(log, ["a up", "a down"])


class DeadMountTests(SimpleTestCase):
    def test_a_mount_whose_lifespan_died_answers_503_and_is_logged(self):
        async def dies(scope, receive, send):
            if scope["type"] == "lifespan":
                await receive()
                await send({"type": "lifespan.startup.complete"})
                raise RuntimeError("the service fell over")
            raise AssertionError("a dead mount must not be called")

        async def go():
            app = MountDispatcher(_recorder([], "django"), [("/a/", dies)])
            inbox, sent = asyncio.Queue(), []

            async def send(message):
                sent.append(message)

            lifespan = asyncio.ensure_future(app({"type": "lifespan"}, inbox.get, send))
            await inbox.put({"type": "lifespan.startup"})
            for _ in range(5):
                await asyncio.sleep(0)
            await app({"type": "http", "path": "/a/"}, None, send)
            await inbox.put({"type": "lifespan.shutdown"})
            await lifespan
            return sent

        with self.assertLogs("core.plugins.asgi", level="ERROR") as logs:
            sent = asyncio.run(go())
        self.assertIn(503, [m.get("status") for m in sent])
        self.assertIn("stopped while the server is running", logs.output[0])


class RegistryTests(SimpleTestCase):
    def test_no_mounts_means_djangos_own_application(self):
        django = object()
        with override_settings(GOLDEN_PLUGINS=[]):
            self.assertIs(with_plugin_mounts(django), django)

    def test_a_plugin_mount_is_served(self):
        async def app(scope, receive, send):
            return None

        with override_settings(GOLDEN_PLUGINS=[_mount_plugin({"/thing/": app})]):
            self.assertEqual(plugin_registry.get_asgi_mounts(), [("/thing/", app)])
            self.assertIsInstance(with_plugin_mounts(object()), MountDispatcher)

    def test_malformed_and_overlapping_prefixes_fail_startup(self):
        async def app(scope, receive, send):
            return None

        for bad in ("/", "thing/", "/thing", "//", "/api/", "/api/v1/mine/", "/erp/x/", "/admin/"):
            with self.subTest(prefix=bad), override_settings(
                    GOLDEN_PLUGINS=[_mount_plugin({bad: app})]):
                with self.assertRaises(ImproperlyConfigured):
                    plugin_registry.get_asgi_mounts()
        with override_settings(GOLDEN_PLUGINS=[_mount_plugin({"/thing/": "not callable"})]):
            with self.assertRaises(ImproperlyConfigured):
                plugin_registry.get_asgi_mounts()
        with override_settings(GOLDEN_PLUGINS=[
                _mount_plugin({"/thing/": app}, "one"), _mount_plugin({"/thing/deeper/": app}, "two")]):
            with self.assertRaises(ImproperlyConfigured):
                plugin_registry.get_asgi_mounts()


class AddOnStaysOutOfCoreTests(SimpleTestCase):
    """The MCP server and its tool library are an add-on: nothing outside may
    import them. The exceptions are named here, one by one."""

    #: The staff chat's in-process tool path, kept for one release beside the
    #: MCP client. Imports inside a function only, so the chat loads without
    #: the add-on. They go when that path does.
    IN_PROCESS_CHAT = {"chat/tools.py", "chat/llm/tool_schema.py"}
    #: Tests of other apps that check themselves against the tool library.
    TESTS = {"chat/test_m3_llm_abuse.py", "parties/tests/test_api.py",
             "core/tests/test_tool_library_moved.py"}  # the old-name alias

    def _importers(self):
        addon = REPO / "golden_erp" / "addons" / "mcp_server"
        found = {}
        for path in REPO.rglob("*.py"):
            if addon in path.parents or any(part.startswith(".") or part == "node_modules"
                                            for part in path.relative_to(REPO).parts):
                continue
            try:
                tree = ast.parse(path.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            top_level = {id(node) for node in tree.body}
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
                if any("addons.mcp_server" in name or name == "erp_assist" or name.startswith("erp_assist.")
                       for name in names):
                    rel = str(path.relative_to(REPO))
                    found[rel] = found.get(rel, False) or id(node) in top_level
        return found

    def test_nothing_outside_the_add_on_imports_it(self):
        importers = self._importers()
        self.assertEqual(sorted(importers), sorted(self.IN_PROCESS_CHAT | self.TESTS))

    def test_the_chat_imports_it_only_inside_a_function(self):
        importers = self._importers()
        self.assertEqual([rel for rel in sorted(self.IN_PROCESS_CHAT) if importers[rel]], [])
