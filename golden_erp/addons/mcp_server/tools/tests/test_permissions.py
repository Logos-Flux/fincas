"""The per-tool permission table is held to the code and to the API.

Three independent checks, so a wrong entry cannot pass quietly:

- the table equals what the tools' source and the API's own permission check
  say (``tool_requests.derived_permissions``);
- a service account holding exactly a tool's declared permissions is never
  refused (403) on any request that tool can make, sent for real;
- an account holding nothing is refused, and a tool marked ``NO_CONTRACT`` is
  refused even to an account holding every permission.
"""

from __future__ import annotations

from django.contrib.auth.models import Group, Permission
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from core.models import Company
from core.service_accounts import ensure_service_account, issue_api_key
from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.permissions import (
    NO_CONTRACT,
    TOOL_PERMISSIONS,
    permissions_for,
    tools_visible_to,
)
from golden_erp.addons.mcp_server.tools.tests.tool_requests import UNRESOLVED, derived_permissions, tool_requests


def _entry(tool: str, perms) -> str:
    if perms is None:
        return f'    "{tool}": NO_CONTRACT,'
    return f'    "{tool}": ({"".join(repr(p).replace(chr(39), chr(34)) + ", " for p in perms).rstrip()}),'


class TableMatchesCodeTests(SimpleTestCase):
    def test_every_tool_has_an_entry_and_no_entry_is_stale(self):
        registered = {tool.name for tool in mcp_adapter.mcp._tool_manager.list_tools()}
        self.assertEqual(
            registered - set(TOOL_PERMISSIONS), set(),
            "Tools with no entry in golden_erp/addons/mcp_server/tools/permissions.py",
        )
        self.assertEqual(
            set(TOOL_PERMISSIONS) - registered, set(),
            "Entries in golden_erp/addons/mcp_server/tools/permissions.py for tools that no longer exist",
        )

    def test_every_request_of_every_tool_can_be_read_from_the_source(self):
        requests = tool_requests()
        self.assertEqual([t for t, found in requests.items() if not found], [],
                         "Tools the reader found no API request for")
        unreadable = sorted(t for t, found in requests.items()
                            if any(path == UNRESOLVED for _, path in found))
        self.assertEqual(unreadable, [],
                         "Tools with a URL tool_requests.py cannot work out")

    def test_the_table_is_what_the_code_and_the_api_say(self):
        derived = derived_permissions()
        wrong = [tool for tool in sorted(derived)
                 if tool in TOOL_PERMISSIONS and TOOL_PERMISSIONS[tool] != derived[tool]]
        self.assertEqual(
            wrong, [],
            "golden_erp/addons/mcp_server/tools/permissions.py is out of date. Corrected entries:\n"
            + "\n".join(_entry(tool, derived[tool]) for tool in wrong),
        )


class VisibleToolsTests(SimpleTestCase):
    def test_a_staff_principal_sees_every_tool(self):
        self.assertEqual(tools_visible_to(None), set(TOOL_PERMISSIONS))

    def test_a_caller_with_nothing_sees_only_the_public_catalog_tools(self):
        visible = tools_visible_to(())
        self.assertIn("find_product", visible)
        self.assertNotIn("list_orders", visible)
        self.assertEqual(visible, {t for t, p in TOOL_PERMISSIONS.items() if p == ()})

    def test_a_tool_needs_all_of_its_permissions(self):
        needed = permissions_for("create_order")
        self.assertGreater(len(needed), 1)
        self.assertIn("create_order", tools_visible_to(needed))
        self.assertNotIn("create_order", tools_visible_to(needed[1:]))

    def test_no_permission_set_reveals_a_no_contract_tool(self):
        everything = {p for perms in TOOL_PERMISSIONS.values() if perms for p in perms}
        visible = tools_visible_to(everything)
        for tool, perms in TOOL_PERMISSIONS.items():
            self.assertEqual(tool in visible, perms is not NO_CONTRACT, tool)

    def test_a_reader_role_sees_reads_and_not_writes(self):
        visible = tools_visible_to({"orders.view_order"})
        self.assertIn("get_order", visible)
        self.assertNotIn("update_order", visible)


@override_settings(API_KEY="")
class TableMatchesApiTests(TestCase):
    """Every request of every tool, sent to the real API as a service account."""

    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name="Example Supply, Inc")
        cls.account = ensure_service_account("tool-permission-probe", [], company=cls.company)
        _, cls.key = issue_api_key(cls.account, name="probe")
        cls.group = Group.objects.create(name="tool-permission-probe")
        cls.account.groups.add(cls.group)
        cls.requests = tool_requests()

    def _hold(self, perms) -> None:
        found = []
        for perm in perms:
            app_label, codename = perm.split(".", 1)
            found.append(Permission.objects.get(
                content_type__app_label=app_label, codename=codename))
        self.group.permissions.set(found)

    def _statuses(self, tool: str) -> dict[tuple[str, str], int]:
        api = APIClient(HTTP_AUTHORIZATION=f"Api-Key {self.key}")
        out = {}
        for method, path in sorted(self.requests[tool]):
            send = getattr(api, method.lower())
            response = send(path) if method in ("GET", "DELETE") else send(path, {}, format="json")
            out[(method, path)] = response.status_code
        return out

    def test_the_declared_permissions_are_enough(self):
        refused = {}
        for tool, perms in TOOL_PERMISSIONS.items():
            if perms is NO_CONTRACT:
                continue
            self._hold(perms)
            bad = {req: code for req, code in self._statuses(tool).items() if code in (401, 403)}
            if bad:
                refused[tool] = bad
        self.assertEqual(refused, {}, "Refused although the account holds the declared permissions")

    def test_an_account_holding_nothing_is_refused(self):
        self._hold(())
        allowed = []
        for tool, perms in TOOL_PERMISSIONS.items():
            if not perms:  # public catalog reads, and NO_CONTRACT (checked below)
                continue
            if 403 not in self._statuses(tool).values():
                allowed.append(tool)
        self.assertEqual(allowed, [], "Not refused although the account holds no permission")

    def test_no_contract_tools_are_refused_whatever_the_account_holds(self):
        self.group.permissions.set(Permission.objects.all())
        usable = []
        for tool, perms in TOOL_PERMISSIONS.items():
            if perms is not NO_CONTRACT:
                continue
            # 403: the gate refuses. 404: this release ships no such endpoint.
            if not {403, 404} & set(self._statuses(tool).values()):
                usable.append(tool)
        self.assertEqual(usable, [], "Marked NO_CONTRACT but a service account can use it")
