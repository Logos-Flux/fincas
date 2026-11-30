"""The MCP add-on, end to end: real ASGI dispatcher, real API, real credentials.

TransactionTestCase: the API runs its views on worker threads with their own
database connections, which cannot see an open test transaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
from django.contrib.auth.models import User
from django.core.asgi import get_asgi_application
from django.test import TransactionTestCase, override_settings

from core.models import Company
from core.plugins.asgi import MountDispatcher, with_plugin_mounts
from core.service_accounts import ensure_service_account, issue_api_key
from customers.models import Customer
from golden_erp.addons.mcp_server.server import CallerMiddleware, build_app
from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.core import ClientPool
from golden_erp.addons.mcp_server.tools.permissions import TOOL_PERMISSIONS, tools_visible_to
from orders.models import Order

PLUGIN = "golden_erp.addons.mcp_server.plugin.McpServerPlugin"
LEGACY_KEY = "mcp-addon-legacy-key"
ROLES = [
    {"name": "order-reader", "label": "Order reader", "kind": "service",
     "permissions": ["orders.view_order"]},
    {"name": "order-desk", "label": "Order desk", "kind": "service",
     "permissions": ["orders.view_order", "orders.change_order"]},
]
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@contextlib.asynccontextmanager
async def running(app):
    """Send the server's startup and shutdown events to an ASGI application."""
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()
    task = asyncio.ensure_future(app({"type": "lifespan", "asgi": {"version": "3.0"}}, inbox.get, outbox.put))
    await inbox.put({"type": "lifespan.startup"})
    started = await outbox.get()
    assert started["type"] == "lifespan.startup.complete", started
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await outbox.get()
        await task


@override_settings(API_KEY=LEGACY_KEY, GOLDEN_ROLES=ROLES, ALLOWED_HOSTS=["testserver"])
class McpServerTests(TransactionTestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Example Supply, Inc")
        self.other_company = Company.objects.create(name="Other Trading, LLC")
        self.customer = Customer.objects.create(
            first_name="Ada", last_name="Lovelace", email="ada-mcp@example.com", company=self.company)
        self.order = Order.objects.create(
            customer=self.customer, company=self.company, status=Order.Status.PENDING)
        User.objects.get_or_create(
            username="api-service", defaults={"is_superuser": True, "is_staff": True})
        self.reader = self._key("reader", "order-reader", self.company)
        self.desk = self._key("desk", "order-desk", self.company)
        self.elsewhere = self._key("elsewhere", "order-reader", self.other_company)
        self.django = get_asgi_application()

    def tearDown(self):
        mcp_adapter.mcp.middleware[:] = [
            m for m in mcp_adapter.mcp.middleware if not isinstance(m, CallerMiddleware)]

    def _key(self, name, role, company) -> str:
        account = ensure_service_account(name, [role], company=company)
        _, raw = issue_api_key(account, name=name)
        return f"Api-Key {raw}"

    def _app(self):
        """Django plus the add-on, as config/asgi.py builds it. Tool calls reach
        the API in this process instead of over the network."""
        pool = ClientPool("http://testserver", transport=httpx.ASGITransport(self.django))
        return MountDispatcher(self.django, [("/mcp/", build_app(pool=pool))])

    def _run(self, calls):
        """``calls``: [(authorization or None, json-rpc body)] -> [httpx.Response]."""
        async def go():
            app = self._app()
            async with running(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://testserver") as http:
                    out = []
                    for authorization, body in calls:
                        headers = dict(HEADERS)
                        if authorization:
                            headers["Authorization"] = authorization
                        out.append(await http.post("/mcp/", headers=headers, json=body))
                    return out
        return asyncio.run(go())

    @staticmethod
    def _list():
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    @staticmethod
    def _call(name, **arguments):
        return {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}

    @staticmethod
    def _names(response) -> set[str]:
        return {tool["name"] for tool in response.json()["result"]["tools"]}

    @staticmethod
    def _tool_result(response):
        result = response.json()["result"]
        text = result["content"][0]["text"] if result.get("content") else ""
        return result, text

    # ---- signing in --------------------------------------------------------

    def test_no_credential_is_401_before_the_protocol(self):
        (response,) = self._run([(None, self._list())])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Api-Key")
        self.assertNotIn("result", response.json())

    def test_a_wrong_or_malformed_credential_is_401(self):
        responses = self._run([
            ("Api-Key gk_00000000_not-a-real-secret", self._list()),
            ("Api-Key nonsense", self._list()),
            ("Bearer not.a.jwt", self._list()),
            ("Basic dXNlcjpwYXNz", self._list()),
        ])
        self.assertEqual([r.status_code for r in responses], [401, 401, 401, 401])

    def test_a_revoked_key_is_refused(self):
        from django.utils import timezone

        from core.models import ApiKey

        ApiKey.objects.filter(user__username="svc-reader").update(revoked_at=timezone.now())
        (response,) = self._run([(self.reader, self._list())])
        self.assertEqual(response.status_code, 401)

    def test_the_storefront_identity_is_refused(self):
        from core.authentication import issue_api_jwt

        token = issue_api_jwt(sub="storefront")
        (response,) = self._run([(f"Bearer {token}", self._list())])
        self.assertEqual(response.status_code, 403)

    def test_a_bearer_minted_from_a_service_key_signs_in_as_that_account(self):
        from core.authentication import issue_api_jwt
        from core.models import ApiKey

        key = ApiKey.objects.get(user__username="svc-reader")
        token = issue_api_jwt(sub="svc-reader", key=key)
        (response,) = self._run([(f"Bearer {token}", self._list())])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._names(response), tools_visible_to({"orders.view_order"}))

    def test_only_post_is_served(self):
        async def go():
            app = self._app()
            async with running(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://testserver") as http:
                    headers = {**HEADERS, "Authorization": self.reader}
                    return [await http.get("/mcp/", headers=headers),
                            await http.delete("/mcp/", headers=headers)]
        self.assertEqual([r.status_code for r in asyncio.run(go())], [405, 405])

    def test_a_tool_name_that_is_not_text_is_refused_not_crashed_on(self):
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": ["get_order"], "arguments": {}}}
        (response,) = self._run([(self.reader, body)])
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._tool_result(response)[0]["isError"])

    # ---- what a caller sees -------------------------------------------------

    def test_a_service_account_sees_only_what_its_roles_can_use(self):
        reader, desk = self._run([(self.reader, self._list()), (self.desk, self._list())])
        self.assertEqual(self._names(reader), tools_visible_to({"orders.view_order"}))
        self.assertIn("get_order", self._names(reader))
        self.assertNotIn("update_order_status", self._names(reader))
        self.assertIn("update_order_status", self._names(desk))
        self.assertNotIn("create_purchase_order", self._names(desk))

    def test_the_legacy_full_access_key_sees_every_tool(self):
        (response,) = self._run([(f"Api-Key {LEGACY_KEY}", self._list())])
        self.assertEqual(self._names(response), set(TOOL_PERMISSIONS))

    # ---- what a call does ---------------------------------------------------

    def test_a_call_reaches_the_api_as_the_caller(self):
        (response,) = self._run([(self.reader, self._call("get_order", order_id=str(self.order.pk)))])
        result, text = self._tool_result(response)
        self.assertFalse(result.get("isError"), text)
        self.assertEqual(json.loads(text)["id"], str(self.order.pk))

    def test_a_caller_pinned_to_another_company_does_not_get_the_order(self):
        mine, theirs = self._run([
            (self.reader, self._call("get_order", order_id=str(self.order.pk))),
            (self.elsewhere, self._call("get_order", order_id=str(self.order.pk))),
        ])
        self.assertEqual(json.loads(self._tool_result(mine)[1])["id"], str(self.order.pk))
        refused = json.loads(self._tool_result(theirs)[1])
        self.assertIn("error", refused)
        self.assertNotIn("customer", refused)

    def test_a_tool_outside_the_callers_roles_is_unknown_and_does_nothing(self):
        call = self._call("update_order_status", order_id=str(self.order.pk), status="awaiting_payment")
        (response,) = self._run([(self.reader, call)])
        result, text = self._tool_result(response)
        self.assertTrue(result["isError"])
        self.assertEqual(text, "Unknown tool: update_order_status")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)

    def test_the_same_call_works_for_a_role_that_has_it(self):
        call = self._call("update_order_status", order_id=str(self.order.pk), status="awaiting_payment")
        (response,) = self._run([(self.desk, call)])
        result, text = self._tool_result(response)
        self.assertFalse(result.get("isError"), text)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.AWAITING_PAYMENT)

    def test_an_unregistered_name_gets_the_same_answer_as_a_hidden_tool(self):
        hidden, missing = self._run([
            (self.reader, self._call("update_order_status", order_id="x", status="y")),
            (self.reader, self._call("no_such_tool")),
        ])
        self.assertEqual(self._tool_result(hidden)[0]["isError"], True)
        self.assertEqual(self._tool_result(missing)[0]["isError"], True)
        self.assertEqual(self._tool_result(missing)[1], "Unknown tool: no_such_tool")

    def test_a_call_that_skipped_the_caller_middleware_cannot_use_the_servers_own_key(self):
        """The web process holds a full-access key for the staff chat. A tool
        call that reached a tool without the caller's client must fail."""
        import os
        from unittest import mock

        async def go():
            app = self._app()
            # Simulate the gap: the middleware that leases the caller's client is gone.
            mcp_adapter.mcp.middleware[:] = [
                m for m in mcp_adapter.mcp.middleware if not isinstance(m, CallerMiddleware)]
            async with running(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://testserver") as http:
                    return await http.post(
                        "/mcp/", headers={**HEADERS, "Authorization": self.reader},
                        json=self._call("list_purchase_orders"))

        env = {"GOLDEN_ERP_API_KEY": LEGACY_KEY, "GOLDEN_ERP_BASE": "http://testserver"}
        with mock.patch.dict(os.environ, env), mock.patch.object(mcp_adapter, "_shared_client", None):
            response = asyncio.run(go())
        answer = json.loads(self._tool_result(response)[1])
        self.assertEqual(answer["error"], "ERPAuthError")
        self.assertIn("no caller credential", answer["message"])

    def test_the_single_exchange_protocol_gets_the_same_treatment(self):
        """Protocol 2026-07-28 takes another path through the library."""
        envelope = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }

        def request(authorization, body):
            headers = {**HEADERS, "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": body["method"]}
            name = body.get("params", {}).get("name")
            if name:
                headers["Mcp-Name"] = name
            if authorization:
                headers["Authorization"] = authorization
            return headers, {**body, "params": {**body.get("params", {}), "_meta": envelope}}

        async def go():
            app = self._app()
            async with running(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://testserver") as http:
                    out = []
                    for authorization, body in (
                        (None, self._list()),
                        (self.reader, self._list()),
                        (self.reader, self._call("update_order_status",
                                                 order_id=str(self.order.pk), status="awaiting_payment")),
                        (self.reader, self._call("get_order", order_id=str(self.order.pk))),
                    ):
                        headers, payload = request(authorization, body)
                        out.append(await http.post("/mcp/", headers=headers, json=payload))
                    return out

        anonymous, listed, hidden, allowed = asyncio.run(go())
        self.assertEqual(anonymous.status_code, 401)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(self._names(listed), tools_visible_to({"orders.view_order"}))
        result, text = self._tool_result(hidden)
        self.assertTrue(result["isError"])
        self.assertEqual(text, "Unknown tool: update_order_status")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)
        result, text = self._tool_result(allowed)
        self.assertFalse(result.get("isError"), text)
        self.assertEqual(json.loads(text)["id"], str(self.order.pk))

    # ---- beside Django ------------------------------------------------------

    def test_everything_else_still_goes_to_django(self):
        async def go():
            app = self._app()
            async with running(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://testserver") as http:
                    return await http.get(
                        f"/api/v1/orders/orders/{self.order.pk}/", headers={"Authorization": self.reader})
        response = asyncio.run(go())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], str(self.order.pk))

    def test_enabled_by_the_plugin_setting_and_absent_without_it(self):
        with override_settings(GOLDEN_PLUGINS=[]):
            self.assertIs(with_plugin_mounts(self.django), self.django)
        with override_settings(GOLDEN_PLUGINS=[PLUGIN]):
            self.assertIsInstance(with_plugin_mounts(self.django), MountDispatcher)
