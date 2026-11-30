"""The assistant tool library lives in the MCP server add-on.

Two promises: the old name ``erp_assist`` still imports (REMOVE IN v0.6.0 with
``erp_assist/__init__.py``), and the project runs where the ``mcp`` package is
not installed and the add-on is off.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import warnings
from pathlib import Path

from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
NEW = "golden_erp.addons.mcp_server.tools"


def _forget_alias():
    for name in [n for n in sys.modules if n == "erp_assist" or n.startswith("erp_assist.")]:
        del sys.modules[name]
    sys.meta_path[:] = [f for f in sys.meta_path
                        if not (type(f).__name__ == "_AliasFinder" and type(f).__module__ == "erp_assist")]


class OldNameTests(SimpleTestCase):
    def setUp(self):
        self.addCleanup(_forget_alias)
        _forget_alias()

    def test_the_old_name_warns_once(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            importlib.import_module("erp_assist")
        messages = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
        self.assertEqual(len(messages), 1)
        self.assertIn(NEW, messages[0])
        self.assertIn("v0.6.0", messages[0])

    def test_old_and_new_names_are_one_module(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            old_orders = importlib.import_module("erp_assist.core.orders")
            from erp_assist.core import use_client as old_use_client  # noqa: PLC0415
            from erp_assist.permissions import TOOL_PERMISSIONS as old_table  # noqa: PLC0415

            from erp_assist import mcp_adapter as old_adapter  # noqa: PLC0415
        self.assertIs(old_orders, importlib.import_module(f"{NEW}.core.orders"))
        self.assertEqual(old_orders.__name__, f"{NEW}.core.orders")
        new_adapter = importlib.import_module(f"{NEW}.mcp_adapter")
        # One module, so every tool is registered once.
        self.assertIs(old_adapter, new_adapter)
        self.assertIs(old_adapter.mcp, new_adapter.mcp)
        self.assertIs(old_use_client, importlib.import_module(f"{NEW}.core").use_client)
        self.assertIs(old_table, importlib.import_module(f"{NEW}.permissions").TOOL_PERMISSIONS)

    def test_a_name_that_does_not_exist_is_reported_under_the_old_spelling(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with self.assertRaises(ModuleNotFoundError) as raised:
                importlib.import_module("erp_assist.no_such_module")
        self.assertIn("erp_assist.no_such_module", str(raised.exception))


WITHOUT_MCP = r"""
import asyncio, importlib.util, sys
# As on a machine where the extra was never installed.
sys.modules["mcp"] = None
sys.modules["mcp_types"] = None
import django
django.setup()
from django.conf import settings
from django.urls import get_resolver

assert not any("mcp_server" in entry for entry in settings.GOLDEN_PLUGINS), settings.GOLDEN_PLUGINS
get_resolver().url_patterns            # every URL module of the project
import config.asgi                     # the ASGI entry point
import chat.views, chat.tools, chat.llm.tool_schema, chat.mcp_client
from chat.apps import check_chat_has_tools

loaded = sorted(n for n in sys.modules
                if n.startswith(("golden_erp.addons.mcp_server", "erp_assist")) and sys.modules[n] is not None)
assert loaded == [], loaded
assert importlib.util.find_spec("mcp") is None

# The chat still answers; it has no tools, and says so at start-up.
assert asyncio.run(chat.tools.tool_schemas()) == []
try:
    asyncio.run(chat.tools.execute_tool_call("list_orders", {}))
except chat.tools.UnknownTool:
    pass
else:
    raise AssertionError("a tool ran without the tool library")
assert [m.id for m in check_chat_has_tools(None)] == ["chat.W001"]
print("ok")
"""


class CoreRunsWithoutTheAddOnTests(SimpleTestCase):
    def test_project_starts_and_the_chat_answers_without_mcp(self):
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings.test", "PYTHONPATH": str(REPO)}
        env.pop("CHAT_TOOLS_VIA_MCP", None)
        done = subprocess.run([sys.executable, "-c", WITHOUT_MCP], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        self.assertEqual(done.stdout.strip().splitlines()[-1], "ok")

    def test_the_warning_goes_when_the_chat_uses_a_server_or_the_extra_is_installed(self):
        from chat.apps import check_chat_has_tools  # noqa: PLC0415

        self.assertEqual(check_chat_has_tools(None), [])  # the test environment has the extra
