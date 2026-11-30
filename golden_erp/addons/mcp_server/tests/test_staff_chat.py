"""The staff chat as a client of the add-on, end to end.

The chat's own code (``chat.tools``) against the real server, the real API and
a real ``staff-chat`` service account. Nothing is faked but the network.
"""

from __future__ import annotations

import asyncio

import httpx
from django.contrib.auth.models import User
from django.core.asgi import get_asgi_application
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from chat import mcp_client
from chat.apps import check_chat_tool_server
from chat.llm.tool_schema import anthropic_tool_schemas
from chat.tools import UnknownTool, execute_tool_call, tool_schemas
from core.models import Company
from core.plugins.asgi import MountDispatcher
from core.service_accounts import ensure_service_account, issue_api_key
from customers.models import Customer
from golden_erp.addons.mcp_server.roles import staff_chat_role
from golden_erp.addons.mcp_server.server import CallerMiddleware, build_app
from golden_erp.addons.mcp_server.tests.test_server import running
from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.core import ClientPool, ERPClient, ERPConfig, use_client
from golden_erp.addons.mcp_server.tools.permissions import NO_CONTRACT, TOOL_PERMISSIONS
from orders.models import Order

OPENED = {"create_product", "update_product", "set_product_visibility",
          "send_order_confirmation", "move_stage"}
ROLES = [
    staff_chat_role(),
    {**staff_chat_role(without=("orders.change_order",)), "name": "staff-chat-narrow"},
]


class StaffChatRoleTests(SimpleTestCase):
    def test_the_role_holds_what_every_tool_needs(self):
        held = set(staff_chat_role()["permissions"])
        for tool, needed in TOOL_PERMISSIONS.items():
            if needed is not NO_CONTRACT:
                self.assertLessEqual(set(needed), held, tool)

    def test_a_permission_can_be_left_out(self):
        narrow = set(staff_chat_role(without=("orders.change_order",))["permissions"])
        self.assertNotIn("orders.change_order", narrow)
        self.assertLessEqual(set(TOOL_PERMISSIONS["get_order"]), narrow)

    def test_a_permission_no_tool_needs_is_an_error(self):
        with self.assertRaises(ValueError):
            staff_chat_role(without=("orders.no_such_permission",))

    def test_turned_on_without_a_key_fails_the_system_check(self):
        with override_settings(CHAT_TOOLS_VIA_MCP=True, CHAT_MCP_API_KEY=""):
            self.assertEqual([m.id for m in check_chat_tool_server(None)], ["chat.E001"])
        with override_settings(CHAT_TOOLS_VIA_MCP=True, CHAT_MCP_API_KEY="k"):
            self.assertEqual(check_chat_tool_server(None), [])
        with override_settings(CHAT_TOOLS_VIA_MCP=False, CHAT_MCP_API_KEY=""):
            self.assertEqual(check_chat_tool_server(None), [])


@override_settings(API_KEY="staff-chat-legacy-key", GOLDEN_ROLES=ROLES, ALLOWED_HOSTS=["testserver"],
                   CHAT_TOOLS_VIA_MCP=True, CHAT_MCP_URL="http://testserver/mcp/")
class StaffChatTests(TransactionTestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        self.customer = Customer.objects.create(
            first_name="Ada", last_name="Lovelace", email="ada-chat@example.com", company=self.company)
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, status=Order.Status.PENDING)
        User.objects.get_or_create(
            username="api-service", defaults={"is_superuser": True, "is_staff": True})
        self.key = self._key("staff-chat", "staff-chat")
        self.narrow_key = self._key("staff-chat-narrow", "staff-chat-narrow")
        self.django = get_asgi_application()
        mcp_client.forget_listing()

    def tearDown(self):
        mcp_client.transport = None
        mcp_client.forget_listing()
        mcp_adapter.mcp.middleware[:] = [
            m for m in mcp_adapter.mcp.middleware if not isinstance(m, CallerMiddleware)]

    def _key(self, name, role) -> str:
        account = ensure_service_account(name, [role], company=self.company)
        return issue_api_key(account, name=name)[1]

    def _chat(self, work, key=None):
        """Run ``work()`` (the chat's own coroutines) against a live server."""
        async def go():
            pool = ClientPool("http://testserver", transport=httpx.ASGITransport(self.django))
            app = MountDispatcher(self.django, [("/mcp/", build_app(pool=pool))])
            async with running(app):
                mcp_client.transport = httpx.ASGITransport(app)
                return await work()
        with override_settings(CHAT_MCP_API_KEY=self.key if key is None else key):
            return asyncio.run(go())

    def test_the_chat_is_offered_every_tool_a_service_role_can_hold(self):
        offered = {s["name"]: s for s in self._chat(tool_schemas)}
        expected = {tool for tool, needed in TOOL_PERMISSIONS.items() if needed is not NO_CONTRACT}
        self.assertEqual(set(offered), expected)
        self.assertLessEqual(OPENED, set(offered))

    def test_a_tool_is_described_to_the_model_as_it_was_in_process(self):
        offered = {s["name"]: s for s in self._chat(tool_schemas)}
        for schema in anthropic_tool_schemas():
            if schema["name"] in offered:
                self.assertEqual(offered[schema["name"]], schema, schema["name"])

    def test_a_read_returns_what_the_tool_returns(self):
        result = self._chat(lambda: execute_tool_call("get_order", {"order_id": str(self.order.pk)}))
        self.assertEqual(result["id"], str(self.order.pk))

    def _in_process(self, name, arguments):
        """What the same tool returns when called in this process."""
        async def call():
            client = ERPClient(
                ERPConfig(base_url="http://testserver", api_key="", authorization=f"Api-Key {self.key}"),
                transport=httpx.ASGITransport(self.django))
            with use_client(client):
                return await getattr(mcp_adapter, name)(**arguments)
        return asyncio.run(call())

    def test_a_list_of_one_none_or_many_comes_back_as_the_tool_returns_it(self):
        search = {"search": "no-such-customer-anywhere"}
        for count, arguments in ((0, search), (1, {}), (2, {})):
            if count == 2:
                Order.objects.create(customer=self.customer, company=self.company,
                                     status=Order.Status.PENDING)
            via_server = self._chat(lambda a=arguments: execute_tool_call("list_orders", a))
            self.assertIsInstance(via_server, list, count)
            self.assertEqual(len(via_server), count)
            self.assertEqual(via_server, self._in_process("list_orders", arguments))

    def test_a_record_comes_back_as_the_tool_returns_it(self):
        arguments = {"order_id": str(self.order.pk)}
        via_server = self._chat(lambda: execute_tool_call("get_order", arguments))
        self.assertEqual(via_server, self._in_process("get_order", arguments))

    def test_a_write_changes_the_record(self):
        result = self._chat(lambda: execute_tool_call(
            "update_order", {"order_id": str(self.order.pk), "fields": {"internal_notes": "Call before delivery"}}))
        self.assertNotIn("error", result, result)
        self.order.refresh_from_db()
        self.assertEqual(self.order.internal_notes, "Call before delivery")

    def test_a_tool_failure_is_an_envelope_the_model_can_read(self):
        result = self._chat(lambda: execute_tool_call(
            "get_order", {"order_id": "00000000-0000-0000-0000-000000000000"}))
        self.assertIn("error", result)

    def test_a_tool_left_out_of_the_role_is_not_offered_and_cannot_be_called(self):
        async def work():
            names = {s["name"] for s in await tool_schemas()}
            try:
                await execute_tool_call(
                    "update_order", {"order_id": str(self.order.pk), "fields": {"internal_notes": "x"}})
            except UnknownTool:
                return names, True
            return names, False
        names, refused = self._chat(work, key=self.narrow_key)
        self.assertNotIn("update_order", names)
        self.assertIn("get_order", names)
        self.assertTrue(refused)
        self.order.refresh_from_db()
        self.assertNotEqual(self.order.internal_notes, "x")

    def test_a_bad_key_leaves_the_chat_without_tools_and_says_why(self):
        async def work():
            schemas = await tool_schemas()
            result = await execute_tool_call("get_order", {"order_id": str(self.order.pk)})
            return schemas, result
        schemas, result = self._chat(work, key="gk_not-a-key")
        self.assertEqual(schemas, [])
        self.assertEqual(result["error"], "ToolServerUnavailable")
        self.assertNotIn("gk_not-a-key", result["message"])

    def test_the_chat_does_not_use_the_key_in_the_environment(self):
        """With the switch on, a call that reaches the tool library carries
        the chat's service credential, never the process-wide key."""
        seen = []
        original = self.django

        async def spy(scope, receive, send):
            if scope["type"] == "http" and scope["path"].startswith("/api/"):
                seen.append(dict(scope["headers"]).get(b"authorization", b"").decode())
            await original(scope, receive, send)

        self.django = spy
        self._chat(lambda: execute_tool_call("get_order", {"order_id": str(self.order.pk)}))
        self.assertEqual(seen, [f"Api-Key {self.key}"] * len(seen))
        self.assertTrue(seen)


class ResultDecodingTests(SimpleTestCase):
    """A server that sends only text blocks (not the add-on)."""

    def test_structured_content_wins_over_text(self):
        result = {"content": [{"type": "text", "text": '{"id": 1}'}],
                  "structuredContent": {"result": [{"id": 1}]}}
        self.assertEqual(mcp_client._value(result), [{"id": 1}])
        self.assertEqual(mcp_client._value({"content": [], "structuredContent": {"result": []}}), [])

    def test_text_that_looks_like_a_number_stays_text(self):
        self.assertEqual(mcp_client._value({"content": [{"type": "text", "text": "123"}]}), "123")

    def test_a_malformed_answer_is_unavailable_not_a_crash(self):
        def invalid(request):
            raise httpx.InvalidURL("no host")

        async def answer(payload, url="http://testserver/mcp/"):
            mcp_client.transport = httpx.MockTransport(
                invalid if payload is None else lambda request: httpx.Response(200, json=payload))
            mcp_client.forget_listing()
            try:
                with override_settings(CHAT_TOOLS_VIA_MCP=True, CHAT_MCP_API_KEY="k", CHAT_MCP_URL=url):
                    schemas = await tool_schemas()
                    try:
                        return schemas, await execute_tool_call("get_order", {})
                    except UnknownTool:  # an empty list: the view answers the model
                        return schemas, {"error": "UnknownTool"}
            finally:
                mcp_client.transport = None
                mcp_client.forget_listing()
        for payload in ({"result": []}, {"result": {"tools": None}}, [], {"error": {"message": "no"}}):
            schemas, result = asyncio.run(answer(payload))
            self.assertEqual(schemas, [], payload)
            self.assertIn(result["error"], ("UnknownTool", "ToolServerUnavailable"), payload)
        schemas, result = asyncio.run(answer(None))
        self.assertEqual(schemas, [])
        self.assertEqual(result["error"], "ToolServerUnavailable")
