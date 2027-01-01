"""Use independent provider clients against real loopback HTTP/1.1 connections."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import ssl
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpcore
import httpx
from aiohttp import web
from httpcore._backends.auto import AutoBackend

from src import provider as adapter
from src.credential_store import (
    CredentialPersistenceError,
    CredentialSourceError,
    ReauthenticationRequiredError,
)
from src.local_codex import LocalCredentialCoordinator


class Config(dict):
    async def save_config_async(self):
        return True


class SharedHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(
            patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})
        )
        self.seen = []
        self.started = asyncio.Event()
        self.resume = asyncio.Event()

        async def handle(req):
            await req.read()
            self.seen.append((req.transport, req.headers.copy()))
            response = web.StreamResponse(headers={"content-type": "text/event-stream"})
            response.set_cookie("origin", req.headers["x-model"])
            await response.prepare(req)
            await response.write(
                b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
            )
            if req.headers.get("x-wait"):
                self.started.set()
                await self.resume.wait()
                if req.transport is None or req.transport.is_closing():
                    return response
            await response.write(
                b'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\ndata: [DONE]\n\n'
            )
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_post("/responses", handle)

        async def handle_models(req):
            self.seen.append((req.transport, req.headers.copy()))
            return web.json_response(
                {
                    "models": [
                        {
                            "slug": "test",
                            "service_tiers": [{"id": "priority"}],
                        }
                    ]
                }
            )

        app.router.add_get("/models", handle_models)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.creds = {
            "account_id": "account",
            "access_token": "token",
            "refresh_token": "refresh",
            "expires": 9999999999,
        }
        self.conf = Config(
            provider_sources=[
                {
                    "type": "OpenAI Subscribe",
                    "id": name,
                    "key": json.dumps(self.creds),
                    "enable": True,
                }
                for name in ("one", "two")
            ]
        )
        self.coordinator = self.coordinator_for_config()
        self.enterContext(
            patch.object(
                adapter.runtime, "get_coordinator", side_effect=lambda: self.coordinator
            )
        )
        self.a = self.make("a")
        self.b = self.make("b")
        self.clients = []
        self.addCleanup(self.resume.set)

    def coordinator_for_config(self):
        return LocalCredentialCoordinator(
            SimpleNamespace(default_conf=self.conf),
            provider_type="OpenAI Subscribe",
            default_source_id="one",
            default_source_factory=dict,
            refresh_credentials=AsyncMock(
                return_value={
                    **self.creds,
                    "access_token": "rotated",
                    "refresh_token": "fresh",
                }
            ),
        )

    def make(self, name):
        p = adapter.ProviderOpenAICodex(
            {
                "id": name,
                "model": "test",
                "type": "OpenAI Subscribe",
                "provider_source_id": "one",
                "key": "",
                "timeout": 20,
                "custom_headers": {"X-Model": name},
            },
            {},
        )
        p.client.base_url = self.base
        self.addAsyncCleanup(p.terminate)
        return p

    async def send(self, provider, sid="one", *, wait=False):
        snap = await self.coordinator.get_snapshot(sid)
        async with provider._source_client(snap) as sdk:
            self.clients.append(sdk._client)
            stream = await provider._create_sse(
                sdk,
                {"input": [], "store": False, "stream": True, "model": "test"},
                {"X-Wait": "1"} if wait else {},
            )
            done = False
            seen = []
            try:
                async for event in stream:
                    seen.append(event["type"])
                    if event["type"] == "response.completed":
                        done = True
                        break
            finally:
                await adapter._finish_sse(stream, completed=done)
            self.assertEqual(seen, ["response.output_text.delta", "response.completed"])
        return self.seen[-1]

    async def chat(self, limit=3):
        return [
            item
            async for item in self.a._stream_from_source(
                "one", {"model": "test", "input": []}, None, request_max_retries=limit
            )
        ]

    async def test_only_failed_dials_get_fast_backoff(self):
        connect = AutoBackend.connect_tcp
        delays = []
        calls = 0

        async def flaky(backend, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise httpcore.ConnectError("synthetic dial failure")
            return await connect(backend, *args, **kwargs)

        async def wait(seconds):
            if seconds:
                delays.append(seconds)

        with (
            patch.object(AutoBackend, "connect_tcp", flaky),
            patch.object(asyncio, "sleep", wait),
        ):
            result = await self.chat()
        self.assertEqual(delays, [0.25, 1.0])
        self.assertEqual((calls, len(self.seen)), (3, 1))
        self.assertEqual(result[-1].completion_text, "ok")

    def assert_single_failed_dial(self, dial):
        self.assertEqual(dial.await_count, 1)
        self.assertFalse(self.seen)

    async def test_cancel_during_unsent_wait(self):
        async def wait(seconds):
            if seconds:
                self.assertEqual(seconds, 0.25)
                raise asyncio.CancelledError

        with (
            patch.object(
                AutoBackend, "connect_tcp", side_effect=httpcore.ConnectTimeout("dial")
            ) as dial,
            patch.object(asyncio, "sleep", wait),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.chat()
        self.assert_single_failed_dial(dial)

    async def test_recheck_provider_after_failed_connect(self):
        async def retire(seconds):
            if seconds:
                self.assertEqual(seconds, 0.25)
                await self.a.terminate()

        with (
            patch.object(
                AutoBackend, "connect_tcp", side_effect=httpcore.ConnectError("dial")
            ) as dial,
            patch.object(asyncio, "sleep", retire),
            self.assertRaises(CredentialSourceError),
        ):
            await self.chat()
        self.assert_single_failed_dial(dial)

    async def test_proxy_tls_failure_requires_positive_trace_before_post(self):
        async def fail(transport, request):
            trace = request.extensions["trace"]
            for method in methods:
                await trace(
                    "http11.send_request_headers.started",
                    {"request": SimpleNamespace(method=method)},
                )
            error = httpcore.ConnectError("handshake")
            if with_start:
                await trace("proxy.start_tls.started", {})
            await trace("proxy.start_tls.failed", {"exception": error})
            raise httpx.ConnectError("handshake", request=request) from error

        for methods, with_start, expected in (
            ([b"CONNECT"], True, httpx.ConnectError),
            ([b"CONNECT", b"POST"], True, httpx.WriteError),
            ([], False, httpx.WriteError),
        ):
            observer = AsyncMock()
            async with httpx.AsyncClient(trust_env=False) as router:
                req = httpx.Request(
                    "POST",
                    "https://example.invalid/responses",
                    extensions={"trace": observer},
                )
                with (
                    patch.object(
                        httpx.AsyncHTTPTransport, "handle_async_request", fail
                    ),
                    self.assertRaises(expected) as caught,
                ):
                    await adapter._BorrowedTransport(router).handle_async_request(req)
                self.assertIs(req.extensions["trace"], observer)
                self.assertEqual(
                    observer.await_count, len(methods) + int(with_start) + 1
                )
                self.assertEqual(
                    isinstance(caught.exception, adapter._UnsentConnectError),
                    expected is httpx.ConnectError,
                )

    async def test_exhausted_budget_skips_unsent_wait(self):
        with (
            patch.object(
                AutoBackend, "connect_tcp", side_effect=httpcore.ConnectError("dial")
            ) as dial,
            self.assertRaises(adapter.APIConnectionError),
        ):
            await self.chat(1)
        self.assert_single_failed_dial(dial)

    async def test_no_replay_when_response_headers_lost_after_post(self):
        original = httpx.AsyncHTTPTransport.handle_async_request

        async def lose(transport, request):
            response = await original(transport, request)
            await response.aclose()
            raise httpx.ReadTimeout("lost headers", request=request)

        with (
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", lose),
            self.assertRaises(adapter.StreamInterrupted),
        ):
            await self.chat()
        self.assertEqual(len(self.seen), 1)

    async def test_http_does_not_allocate_sockets_or_resolve_ws_proxy(self):
        from src import codex_socket

        with patch.object(
            codex_socket,
            "resolve_proxy",
            side_effect=AssertionError("HTTP performed a WebSocket lookup"),
        ):
            first, _ = await self.send(self.a)
            second, _ = await self.send(self.b)
            self.assertIs(first, second)
            self.assertFalse(self.coordinator._socket_pools)
            await self.a.terminate()
            self.assertNotIn("_sockets", self.a.__dict__)
            self.assertNotIn("_sockets", self.b.__dict__)

    async def test_digest_is_bound_to_immutable_login(self):
        snap = self.coordinator.read_snapshot("one")
        tag = adapter.login_tag(snap)
        self.assertIs(tag, adapter.login_tag(snap))
        for name in (
            "access_token",
            "refresh_token",
            "account_id",
            "credential_origin",
        ):
            changed = replace(snap, **{name: "replacement"})
            self.assertNotEqual(adapter.login_tag(changed), tag)
        self.assertEqual(adapter.login_tag(replace(snap, expires=12)), tag)

    async def test_class_level_factory_keeps_its_own_clients_and_defaults(self):
        def factory(provider, _config):
            return adapter.httpx.AsyncClient(
                headers={"x-private-model": provider.provider_config["id"]},
                trust_env=False,
            )

        with patch.object(adapter.ProviderOpenAICodex, "_create_http_client", factory):
            first, h1 = await self.send(self.a)
            second, h2 = await self.send(self.b)
            self.assertIsNot(first, second)
            self.assertEqual((h1["x-private-model"], h2["x-private-model"]), ("a", "b"))
            self.assertIs((await self.send(self.a))[0], first)

    async def test_private_factory_obeys_refresh_shutdown_and_disable(self):
        self.a._create_http_client = lambda _: adapter.httpx.AsyncClient(
            trust_env=False
        )
        await self.send(self.a)
        await self.send(self.b)
        await self.coordinator.get_snapshot("one", force_refresh=True)
        self.assertTrue(all(c.is_closed for c in self.clients))
        await self.send(self.a)
        prior = self.coordinator.read_snapshot("one")
        await self.coordinator.providers.edit("one", enabled=False)
        self.assertTrue(self.clients[-1].is_closed)
        with self.assertRaises(CredentialSourceError):
            async with self.a.source_transport(prior):
                self.fail("Private client accepted a disabled account")
        await self.coordinator.providers.edit("one", enabled=True)
        _, h = await self.send(self.a)
        self.assertNotIn("cookie", h)
        await self.coordinator.http_transports.shutdown()
        self.assertTrue(self.clients[-1].is_closed)
        with self.assertRaises(CredentialSourceError):
            await self.send(self.a)

    async def test_shared_connection_keeps_per_provider_headers_and_cookies(self):
        for provider in (self.a, self.b, self.a, self.b):
            await self.send(provider)
        self.assertEqual(len({s for s, _ in self.seen}), 1)
        self.assertIsNot(self.clients[0], self.clients[1])
        self.assertIs(self.clients[0], self.clients[2])
        self.assertEqual(
            [h.get("cookie") for _, h in self.seen],
            [None, None, "origin=a", "origin=b"],
        )
        self.assertEqual([h["x-model"] for _, h in self.seen], ["a", "b", "a", "b"])
        for _, headers in self.seen:
            self.assertEqual(headers["authorization"], "Bearer token")
            self.assertEqual(headers["chatgpt-account-id"], "account")
        await self.a.terminate()
        self.assertTrue(self.clients[0].is_closed)
        self.assertFalse(self.clients[1].is_closed)
        conn, _ = await self.send(self.b)
        self.assertIs(conn, self.seen[0][0])
        await self.b.terminate()
        self.assertTrue(all(c.is_closed for c in self.clients))
        self.assertFalse(self.coordinator.http_transports.clients)
        with self.assertRaises(CredentialSourceError):
            await self.send(self.a)

    async def test_refresh_retires_both_clients_and_rejects_stale_snapshots(self):
        old = self.coordinator.read_snapshot("one")
        before, _ = await self.send(self.a)
        await self.send(self.b)
        await self.coordinator.get_snapshot("one", force_refresh=True)
        self.assertTrue(all(c.is_closed for c in self.clients))
        after, headers = await self.send(self.b)
        self.assertIsNot(before, after)
        self.assertEqual(headers["authorization"], "Bearer rotated")
        self.assertNotIn("cookie", headers)
        for stale in (
            old,
            replace(
                self.coordinator.read_snapshot("one"), credential_origin="local_codex"
            ),
        ):
            with self.assertRaises(CredentialSourceError):
                async with self.a.source_transport(stale):
                    self.fail("A stale lease must not replace the current generation")
        same, h = await self.send(self.a)
        self.assertIs(after, same)
        self.assertNotIn("cookie", h)

    async def test_same_token_different_source_and_account_must_not_mix(self):
        self.conf["provider_sources"][1]["custom_headers"] = {"X-Model": "fallback"}
        one, _ = await self.send(self.a)
        two, h = await self.send(self.b, "two")
        self.assertIsNot(one, two)
        self.assertEqual(h["x-model"], "fallback")
        self.assertNotIn("cookie", h)
        self.conf["provider_sources"][0]["key"] = json.dumps(
            {**self.creds, "account_id": "new"}
        )
        again, h = await self.send(self.a)
        self.assertIsNot(one, again)
        self.assertIsNot(two, again)
        self.assertEqual(h["chatgpt-account-id"], "new")
        self.assertNotIn("cookie", h)
        self.assertIs((await self.send(self.a, "two"))[0], two)

    async def test_refresh_and_unload_do_not_cut_off_a_busy_stream(self):
        async with asyncio.timeout(8):
            active = asyncio.create_task(self.send(self.a, wait=True))
            try:
                await self.started.wait()
                before = self.seen[0][0]
                await self.coordinator.get_snapshot("one", force_refresh=True)
                new, h = await self.send(self.b)
                self.assertEqual(h["authorization"], "Bearer rotated")
                self.assertIsNot(new, before)
                await self.a.terminate()
                self.assertFalse(self.clients[0].is_closed)
                self.resume.set()
                await active
                self.assertTrue(self.clients[0].is_closed)
                self.assertIs((await self.send(self.b))[0], new)
            finally:
                self.resume.set()
                await asyncio.gather(active, return_exceptions=True)

    async def test_coordinator_and_tls_context_are_isolation_boundaries(self):
        original, _ = await self.send(self.a)
        before = self.coordinator
        self.coordinator = self.coordinator_for_config()
        separate, headers = await self.send(self.b)
        self.assertIsNot(separate, original)
        self.assertNotIn("cookie", headers)
        self.coordinator = before
        with patch.object(
            adapter, "tls_context", return_value=ssl.create_default_context()
        ):
            changed, h = await self.send(self.a)
            self.assertIsNot(changed, original)
            self.assertNotIn("cookie", h)

    async def test_direct_mode_ignores_invalid_environment_at_provider_startup(self):
        self.coordinator.configure_proxy("direct", "")
        with patch.dict(
            os.environ, {"HTTPS_PROXY": "bad://proxy", "https_proxy": "bad://proxy"}
        ):
            provider = self.make("direct")
            await self.send(provider)

    async def test_environment_and_explicit_proxy_choices_are_independent(self):
        observed = []

        async def proxy_request(request):
            observed.append(
                (request.raw_path, request.headers.get("Proxy-Authorization"))
            )
            return web.Response(text="proxy")

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", proxy_request)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        proxy = f"http://name:fixture@127.0.0.1:{runner.addresses[0][1]}"
        before, _ = await self.send(self.a)
        with patch.dict(
            os.environ,
            {"HTTP_PROXY": proxy, "http_proxy": proxy, "NO_PROXY": "", "no_proxy": ""},
        ):
            async with self.b.source_transport(
                self.coordinator.read_snapshot("one")
            ) as (b, _):
                res = await b.get(self.base + "/probe")
                self.assertEqual(res.text, "proxy")
            self.assertTrue(self.clients[0].is_closed)
            self.assertNotIn("fixture", repr(self.coordinator.http_transports.clients))
            self.assertTrue(observed[0][0].startswith("http://"))
            self.assertTrue(observed[0][1].startswith("Basic "))
        after, h = await self.send(self.b)
        self.assertTrue(b.is_closed)
        self.assertNotIn("cookie", h)
        self.assertIsNot(before, after)
        self.conf["provider_sources"][0]["proxy"] = proxy
        async with self.a.source_transport(self.coordinator.read_snapshot("one")) as (
            a,
            _,
        ):
            self.assertEqual((await a.get(self.base + "/probe")).text, "proxy")
        self.assertTrue(self.clients[-1].is_closed)
        self.coordinator.configure_proxy("direct", "")
        with patch.dict(
            os.environ,
            {"HTTP_PROXY": proxy, "http_proxy": proxy, "NO_PROXY": "", "no_proxy": ""},
        ):
            await self.send(self.b)
            async with adapter.oauth.create_proxy_client(
                "test", self.coordinator.effective_proxy()
            ) as client:
                self.assertEqual(
                    (await client.get(self.base + "/models")).status_code, 200
                )
        self.assertEqual(len(observed), 2)
        self.conf["provider_sources"][0]["proxy"] = "http://127.0.0.1:1"
        self.coordinator.configure_proxy("custom", proxy)
        async with self.a.source_transport(self.coordinator.read_snapshot("one")) as (
            custom,
            _,
        ):
            self.assertEqual((await custom.get(self.base + "/models")).text, "proxy")
        self.assertEqual(len(observed), 3)
        self.coordinator.configure_proxy("inherit", "")
        self.conf["provider_sources"][0]["proxy"] = ""
        _, h = await self.send(self.a)
        self.assertNotIn("proxy-authorization", h)
        self.assertTrue(a.is_closed)

    async def test_cancel_busy_member_keeps_another_providers_socket(self):
        async with asyncio.timeout(8):
            active = asyncio.create_task(self.send(self.a, wait=True))
            try:
                await self.started.wait()
                busy = self.seen[0][0]
                idle, _ = await self.send(self.b)
                self.assertIsNot(idle, busy)
                await self.a.terminate()
                self.assertFalse(self.clients[0].is_closed)
                active.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await active
                self.assertTrue(self.clients[0].is_closed)
                self.assertIs((await self.send(self.b))[0], idle)
            finally:
                self.resume.set()
                await asyncio.gather(active, return_exceptions=True)

    async def test_credential_refresh_without_access_token_change_rotates_all_clients(
        self,
    ):
        before, _ = await self.send(self.a)
        await self.send(self.b)
        self.coordinator.update_refresh_credentials(
            AsyncMock(return_value={**self.creds, "refresh_token": "different"})
        )
        await self.coordinator.get_snapshot("one", force_refresh=True)
        self.assertTrue(all(c.is_closed for c in self.clients))
        again, h = await self.send(self.b)
        self.assertIsNot(again, before)
        self.assertNotIn("cookie", h)

    async def test_successful_disable_retires_idle_while_another_account_stays_live(
        self,
    ):
        self.conf["provider_sources"][1]["custom_headers"] = {"X-Model": "other"}
        await self.send(self.a)
        await self.send(self.b)
        separate, _ = await self.send(self.a, "two")
        prior = self.coordinator.read_snapshot("one")
        await self.coordinator.providers.edit("one", enabled=False)
        with self.assertRaises(CredentialSourceError):
            async with self.a.source_transport(prior):
                self.fail("Disabled sources must not be leased")
        self.assertTrue(all(c.is_closed for c in self.clients[:2]))
        self.assertFalse(self.clients[2].is_closed)
        self.assertIs((await self.send(self.a, "two"))[0], separate)

    async def test_new_login_invalidates_only_after_the_save_succeeds(self):
        conn, _ = await self.send(self.a)
        await self.send(self.b)
        save = self.coordinator.providers.save_login
        updated = {**self.creds, "access_token": "new-login"}
        with (
            patch.object(self.conf, "save_config_async", side_effect=OSError("save")),
            self.assertRaises(CredentialPersistenceError),
        ):
            await save("one", "one", updated, creating=False)
        self.assertIs((await self.send(self.a))[0], conn)
        await save("one", "one", updated, creating=False)
        self.assertTrue(all(c.is_closed for c in self.clients))
        new, headers = await self.send(self.b)
        self.assertIsNot(conn, new)
        self.assertNotIn("cookie", headers)
        self.assertEqual(headers["authorization"], "Bearer new-login")

    async def test_local_refresh_and_logout_do_not_restore_old_cookies(self):
        store = SimpleNamespace(login=SimpleNamespace(credentials=self.creds))
        store.read = lambda **_: store.login

        def write_refresh(login, refreshed):
            self.assertIs(login, store.login)
            store.login = SimpleNamespace(credentials=refreshed)
            return True

        store.write_refresh = write_refresh
        self.conf["provider_sources"][0]["credential_mode"] = adapter.LOCAL
        self.coordinator.local_store = store
        await self.send(self.a)
        await self.send(self.b)
        await self.coordinator.get_snapshot("one", force_refresh=True)
        self.assertTrue(all(c.is_closed for c in self.clients))
        first, h = await self.send(self.b)
        self.assertEqual(h["authorization"], "Bearer rotated")
        self.assertNotIn("cookie", h)
        prior, store.login = store.login, None
        with self.assertRaises(ReauthenticationRequiredError):
            await self.coordinator.get_snapshot("one")
        self.assertTrue(self.clients[-1].is_closed)
        store.login = prior
        second, h = await self.send(self.b)
        self.assertIsNot(first, second)
        self.assertNotIn("cookie", h)

    async def test_credential_coordinator_replacement_detaches_old_membership(self):
        await self.send(self.a)
        previous = self.coordinator
        self.coordinator = self.coordinator_for_config()
        _, h = await self.send(self.a)
        self.assertTrue(self.clients[0].is_closed)
        self.assertNotIn("cookie", h)
        self.assertEqual(previous.http_transports.clients, [])

    async def test_plugin_shutdown_with_active_provider_is_safe(self):
        async with self.a.source_transport(self.coordinator.read_snapshot("one")) as (
            client,
            _,
        ):
            with patch.object(
                adapter.runtime, "_credential_coordinator", self.coordinator
            ):
                await adapter.runtime.close_http_transports()
                self.assertFalse(client.is_closed)
                with self.assertRaises(CredentialSourceError):
                    await self.send(self.b)
        self.assertTrue(client.is_closed)

    async def test_oauth_proxy_client_never_logs_proxy_credentials(self):
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = Capture()
        targets = [logging.getLogger(), logging.getLogger("astrbot")]
        for log in targets:
            log.addHandler(handler)
        try:
            client = adapter.oauth.create_proxy_client(
                "OpenAI Codex", "http://alice:supersecret@127.0.0.1:8080"
            )
            await client.aclose()
        finally:
            for log in targets:
                log.removeHandler(handler)
        joined = "\n".join(records)
        self.assertNotIn("supersecret", joined)
        self.assertNotIn("alice", joined)

    async def test_refresh_toctou_retires_mid_refresh_old_route_and_keeps_new_route(
        self,
    ):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_refresh(creds, _proxy):
            entered.set()
            await release.wait()
            return {**creds, "access_token": "rotated", "refresh_token": "fresh"}

        self.coordinator.update_refresh_credentials(slow_refresh)
        refresh_task = asyncio.create_task(
            self.coordinator.get_snapshot("one", force_refresh=True)
        )
        await entered.wait()
        # Pool was empty when refresh started; a request now creates an old-token route.
        old_conn, _ = await self.send(self.a)
        old_client = self.clients[-1]
        self.assertFalse(old_client.is_closed)
        release.set()
        await refresh_task
        self.assertTrue(old_client.is_closed)
        new_conn, headers = await self.send(self.b)
        self.assertIsNot(new_conn, old_conn)
        self.assertEqual(headers["authorization"], "Bearer rotated")

    async def test_local_non_expired_login_replacement_invalidates_idle_transport(self):
        store = SimpleNamespace(login=SimpleNamespace(credentials=self.creds))
        store.read = lambda **_: store.login
        self.conf["provider_sources"][0]["credential_mode"] = adapter.LOCAL
        self.coordinator.local_store = store
        first, _ = await self.send(self.a)
        self.assertFalse(self.clients[-1].is_closed)
        store.login = SimpleNamespace(
            credentials={
                **self.creds,
                "account_id": "account-2",
                "access_token": "replaced-fresh-token",
            }
        )
        snap = await self.coordinator.get_snapshot("one")
        self.assertEqual(snap.access_token, "replaced-fresh-token")
        self.assertTrue(self.clients[-1].is_closed)
        second, headers = await self.send(self.b)
        self.assertIsNot(second, first)
        self.assertEqual(headers["authorization"], "Bearer replaced-fresh-token")

    async def test_concurrent_refresh_during_pre_dispatch_recovers_seamlessly(self):
        self.conf["provider_sources"][0]["oauth_service_tier"] = "priority"
        original_resolve = self.a._resolve_service_tier
        refreshed = False

        async def resolve_with_refresh(coordinator, snapshot, model):
            nonlocal refreshed
            if not refreshed:
                refreshed = True
                await coordinator.get_snapshot("one", force_refresh=True)

        self.a._resolve_service_tier = resolve_with_refresh
        try:
            items = [
                item
                async for item in self.a._stream_from_source(
                    "one",
                    {"model": "test", "input": []},
                    None,
                    request_max_retries=1,
                )
            ]
        finally:
            self.a._resolve_service_tier = original_resolve
        self.assertTrue(any(item.completion_text == "ok" for item in items))
        self.assertEqual(self.seen[-1][1]["authorization"], "Bearer rotated")

    async def test_gc_provider_without_terminate_unpins_shared_wire(self):
        ephemeral = adapter.ProviderOpenAICodex(
            {
                "id": "ephemeral",
                "model": "test",
                "type": "OpenAI Subscribe",
                "provider_source_id": "one",
                "key": "",
                "timeout": 20,
                "custom_headers": {"X-Model": "ephemeral"},
            },
            {},
        )
        ephemeral.client.base_url = self.base
        # A retained Provider can be initialized on a loop that later exits.
        snapshot = self.coordinator.read_snapshot("one")
        await asyncio.to_thread(
            asyncio.run, ephemeral._bind_http_pool(self.coordinator, snapshot)
        )
        await self.send(ephemeral)
        await self.send(self.a)
        ephemeral_client = self.clients[0]
        await ephemeral.client.close()
        registry = self.coordinator.http_transports
        drop = registry.drop_owner
        loops = []

        def record_drop(owner):
            loops.append(asyncio.get_running_loop())
            drop(owner)

        self.enterContext(patch.object(registry, "drop_owner", record_drop))
        refs = [ephemeral]
        del ephemeral

        def collect():
            refs.clear()
            gc.collect()

        await asyncio.to_thread(collect)
        await asyncio.sleep(0)
        self.assertEqual(loops, [asyncio.get_running_loop()])
        await self.a.terminate()
        await self.b.terminate()
        self.assertTrue(ephemeral_client.is_closed)
        self.assertFalse(self.coordinator.http_transports.clients)

    async def test_model_catalog_and_inference_share_one_http_connection(self):
        self.conf["provider_sources"][0]["oauth_service_tier"] = "priority"
        adapter.oauth._catalog_service_tiers.clear()
        adapter.oauth._catalog_fetch_failed_until.clear()
        with patch.object(adapter.oauth, "CODEX_MODELS_URL", f"{self.base}/models"):
            models = await self.a.get_models()
            self.assertEqual(models, ["test"])
            await self.send(self.b)
            # Clear cache and also verify service_tier catalog probe shares connection.
            adapter.oauth._catalog_service_tiers.clear()
            snap = await self.coordinator.get_snapshot("one")
            tier = await self.a._resolve_service_tier(self.coordinator, snap, "test")
            self.assertEqual(tier, "priority")
            await self.send(self.a)
        self.assertEqual(len({s for s, _ in self.seen}), 1)


if __name__ == "__main__":
    unittest.main()
