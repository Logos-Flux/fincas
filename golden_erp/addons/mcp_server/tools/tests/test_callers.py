"""A tool call uses its caller's credential, and callers never share a client.

docs/mcp-single-door.md, step 1. No database and no network: the clients are
built but never asked for anything.
"""

import asyncio

from django.test import SimpleTestCase

from golden_erp.addons.mcp_server.tools import mcp_adapter
from golden_erp.addons.mcp_server.tools.core import ClientPool, ERPClient, ERPConfig, current_client, use_client
from golden_erp.addons.mcp_server.tools.core.client import ERPAuthError


def run(coro):
    return asyncio.run(coro)


def make(authorization="Api-Key gk_aaaaaaaa_one"):
    return ERPClient(ERPConfig(base_url="http://erp.test", api_key="", authorization=authorization))


class UseClientTests(SimpleTestCase):
    def test_the_current_client_wins_over_the_process_wide_one(self):
        async def go():
            shared, scoped = make("Api-Key gk_shared"), make("Api-Key gk_scoped")
            saved, mcp_adapter._shared_client = mcp_adapter._shared_client, shared
            try:
                self.assertIs(await mcp_adapter._get_client(), shared)
                with use_client(scoped):
                    self.assertIs(await mcp_adapter._get_client(), scoped)
                    self.assertIs(current_client(), scoped)
                self.assertIs(await mcp_adapter._get_client(), shared)
                self.assertIsNone(current_client())
            finally:
                mcp_adapter._shared_client = saved
                await shared.aclose()
                await scoped.aclose()
        run(go())

    def test_it_is_put_back_when_the_call_raises(self):
        client = make()
        with self.assertRaises(RuntimeError):
            with use_client(client):
                raise RuntimeError("tool failed")
        self.assertIsNone(current_client())
        run(client.aclose())

    def test_concurrent_calls_each_see_their_own_client(self):
        async def go():
            a, b = make("Api-Key gk_a"), make("Api-Key gk_b")
            seen = {}

            async def call(name, client, first_wait):
                with use_client(client):
                    await asyncio.sleep(first_wait)       # let the other task run inside its own scope
                    seen[name] = await mcp_adapter._get_client()

            await asyncio.gather(call("a", a, 0.02), call("b", b, 0))
            self.assertIs(seen["a"], a)
            self.assertIs(seen["b"], b)
            await a.aclose()
            await b.aclose()
        run(go())

    def test_a_tool_run_inside_the_scope_calls_the_api_as_that_caller(self):
        async def go():
            calls = []

            async def core_fn(client, **kwargs):
                calls.append(client._http.headers["Authorization"])
                return {"ok": True}

            scoped = make("Bearer caller-token")
            with use_client(scoped):
                self.assertEqual(await mcp_adapter._run(core_fn), {"ok": True})
            self.assertEqual(calls, ["Bearer caller-token"])
            await scoped.aclose()
        run(go())


class ConfigTests(SimpleTestCase):
    def test_an_api_key_alone_is_sent_as_before(self):
        client = ERPClient(ERPConfig(base_url="http://erp.test", api_key="gk_env"))
        self.assertEqual(client._http.headers["Authorization"], "Api-Key gk_env")
        run(client.aclose())

    def test_a_forwarded_credential_is_sent_unchanged(self):
        client = make("Bearer abc.def.ghi")
        self.assertEqual(client._http.headers["Authorization"], "Bearer abc.def.ghi")
        run(client.aclose())


class ClientPoolTests(SimpleTestCase):
    def test_one_client_per_credential_and_no_shared_lookup_cache(self):
        async def go():
            pool = ClientPool("http://erp.test/")
            async with pool.lease("Api-Key gk_a") as a1:
                self.assertIs(current_client(), a1)
                self.assertEqual(a1._http.headers["Authorization"], "Api-Key gk_a")
                self.assertEqual(str(a1._http.base_url), "http://erp.test")
            async with pool.lease("Api-Key gk_a") as a2:
                pass
            async with pool.lease("Api-Key gk_b") as b:
                pass
            self.assertIs(a1, a2)
            self.assertIsNot(a1, b)
            self.assertIsNot(a1.lookup_cache, b.lookup_cache)
            self.assertEqual(len(pool), 2)
            self.assertIsNone(current_client())
            await pool.aclose()
            self.assertEqual(len(pool), 0)
        run(go())

    def test_the_pool_does_not_hold_a_credential_in_the_clear(self):
        async def go():
            pool = ClientPool("http://erp.test")
            async with pool.lease("Api-Key gk_12345678_supersecret"):
                pass
            self.assertNotIn("supersecret", repr(list(pool._clients)) + repr(pool._in_use) + repr(pool))
            await pool.aclose()
        run(go())

    def test_no_credential_is_refused_before_any_client_exists(self):
        async def go():
            pool = ClientPool("http://erp.test")
            for empty in ("", "   ", None):
                with self.assertRaises(ERPAuthError):
                    async with pool.lease(empty):
                        self.fail("leased without a credential")
            self.assertEqual(len(pool), 0)
        run(go())

    def test_the_least_recently_used_idle_client_is_closed(self):
        async def go():
            pool = ClientPool("http://erp.test", max_clients=2)
            async with pool.lease("Api-Key gk_a") as a:
                pass
            async with pool.lease("Api-Key gk_b") as b:
                pass
            async with pool.lease("Api-Key gk_a"):      # a is now the most recent
                pass
            async with pool.lease("Api-Key gk_c") as c:
                pass
            self.assertEqual(len(pool), 2)
            self.assertTrue(b._http.is_closed)
            self.assertFalse(a._http.is_closed)
            self.assertFalse(c._http.is_closed)
            await pool.aclose()
        run(go())

    def test_a_client_in_use_is_never_closed(self):
        async def go():
            pool = ClientPool("http://erp.test", max_clients=1)
            async with pool.lease("Api-Key gk_a") as a:
                async with pool.lease("Api-Key gk_b") as b:
                    self.assertFalse(a._http.is_closed)   # over the limit, but both are busy
                    self.assertEqual(len(pool), 2)
                self.assertFalse(a._http.is_closed)       # b went idle and b is the one let go
                self.assertTrue(b._http.is_closed)
            self.assertEqual(len(pool), 1)
            await pool.aclose()
        run(go())

    def test_the_same_caller_twice_at_once_shares_one_client_until_both_finish(self):
        async def go():
            pool = ClientPool("http://erp.test", max_clients=1)
            async with pool.lease("Api-Key gk_a") as first:
                async with pool.lease("Api-Key gk_a") as second:
                    self.assertIs(first, second)
                await pool.forget("Api-Key gk_a")          # still leased once: kept
                self.assertFalse(first._http.is_closed)
            await pool.forget("Api-Key gk_a")
            self.assertTrue(first._http.is_closed)
            self.assertEqual(len(pool), 0)
        run(go())


class PoolUnderLoadTests(SimpleTestCase):
    """Failure modes a server with many callers reaches (found in review)."""

    def test_two_evictions_at_once_do_not_fail_a_finished_call(self):
        async def go():
            pool = ClientPool("http://erp.test", max_clients=1)
            real = ERPClient.aclose

            async def slow_close(client):
                await asyncio.sleep(0)       # let another eviction run meanwhile
                await real(client)

            ERPClient.aclose = slow_close
            try:
                async def one(n):
                    async with pool.lease(f"Api-Key gk_{n:08d}_x"):
                        await asyncio.sleep(0)
                results = await asyncio.gather(*(one(n) for n in range(8)), return_exceptions=True)
            finally:
                ERPClient.aclose = real
                await pool.aclose()
            self.assertEqual([r for r in results if r is not None], [])
        run(go())

    def test_closing_the_pool_under_a_running_call_does_not_raise_in_it(self):
        async def go():
            pool = ClientPool("http://erp.test")
            async with pool.lease("Api-Key gk_aaaaaaaa_one"):
                await pool.aclose()
            self.assertEqual(len(pool), 0)
        run(go())

    def test_a_caller_whose_rights_changed_gets_a_new_client(self):
        async def go():
            pool = ClientPool("http://erp.test")
            async with pool.lease("Api-Key gk_aaaaaaaa_one", holding="before") as first:
                pass
            async with pool.lease("Api-Key gk_aaaaaaaa_one", holding="before") as same:
                pass
            async with pool.lease("Api-Key gk_aaaaaaaa_one", holding="after") as changed:
                pass
            self.assertIs(first, same)
            self.assertIsNot(first, changed)
            self.assertIsNot(first.lookup_cache, changed.lookup_cache)
            await pool.aclose()
        run(go())

    def test_a_config_never_prints_its_credential(self):
        config = ERPConfig(base_url="http://erp.test", api_key="gk_secret_key",
                           authorization="Api-Key gk_secret_header")
        self.assertNotIn("gk_secret", repr(config))

    def test_inside_a_many_caller_server_there_is_no_fallback_to_the_shared_client(self):
        from golden_erp.addons.mcp_server.tools.core import require_caller_client

        async def go():
            shared = make("Api-Key gk_shared")
            saved, mcp_adapter._shared_client = mcp_adapter._shared_client, shared
            try:
                with require_caller_client():
                    with self.assertRaises(ERPAuthError):
                        await mcp_adapter._get_client()
                    # A task started inside inherits the rule.
                    with self.assertRaises(ERPAuthError):
                        await asyncio.ensure_future(mcp_adapter._get_client())
                self.assertIs(await mcp_adapter._get_client(), shared)
            finally:
                mcp_adapter._shared_client = saved
                await shared.aclose()
        run(go())
