"""Exercise the instrumented SDK paths on real loopback HTTP/1.1 sockets."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests" / "transport_bench"), str(ROOT)]

import httpcore
import httpx
from aiohttp import web
from httpcore._backends.auto import AutoBackend
from metrics import AsyncPoolRequest, Trace, clock, current, instrument
from openai import AsyncOpenAI
from openai.types.responses import ResponseTextDeltaEvent
from sdk_control import typed_events

from src import provider as adapter


class TransportBenchTests(unittest.IsolatedAsyncioTestCase):
    def test_offline_pool_and_prewarm_diagnostics(self):
        from analyze import check_observations, clean
        from run import pool_counts

        events = [
            {"reason": reason, "idle_ms": 20}
            for reason in ("reused", "idle_readable", "local_expiry", "pool_close")
        ]
        row = {
            "http_attempts": [
                {"pool_events": events[:2], "returned_idle": False},
                {
                    "pool_events": events[2:],
                    "returned_idle": False,
                    "connection_close": True,
                },
            ],
            "pool_events": events[2:],
        }
        self.assertEqual(clean(row), row)
        self.assertEqual(
            pool_counts([row]),
            dict.fromkeys(
                [
                    "reused",
                    "idle_readable",
                    "local_expiry",
                    "pool_close",
                    "connection_close",
                    "not_returned",
                ],
                1,
            ),
        )
        with self.assertRaises(ValueError):
            clean({"pool_events": [{"reason": "unexpected text"}]})
        model = "gpt-6.2-sol"
        request = {
            "success": True,
            "protocol": "WS",
            "high": True,
            "high_ack": True,
            "store_false": True,
            "model_ack": model,
            "terminal": "completed",
            "events": [],
            "event_count": 0,
            "prewarm_hit": False,
            "reused": False,
        }
        warm = {"sockets": [{"success": True}], "hits": 0, "success": False}
        turn = {
            "arm": "G",
            "model": model,
            "requests": [request],
            "warmup": warm,
            "ok": False,
        }
        check_observations([clean(turn)])
        with self.assertRaises(ValueError):
            check_observations([{**turn, "ok": True}])
        check_observations(
            [{**turn, "ok": True, "warmup": {"sockets": warm["sockets"]}}]
        )
        request.update(prewarm_hit=True, reused=True)
        with self.assertRaises(ValueError):
            check_observations([turn])
        warm.update(hits=1, success=True)
        check_observations([{**turn, "ok": True}])

    async def test_idle_reuse_expiry_peer_disconnect_and_retry_reset(self):
        wires = []

        async def handle(req):
            wires.append(req.transport)
            return web.Response(
                text="ok",
                headers={"Connection": "close"} if "close" in req.query else {},
            )

        app = web.Application()
        app.router.add_post("/responses", handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/responses"
        with ExitStack() as stack:
            instrument(stack)
            for lifetime in (60, 0.01):
                async with httpx.AsyncClient(
                    trust_env=False, limits=httpx.Limits(keepalive_expiry=lifetime)
                ) as client:

                    async def send(query=""):
                        trace = Trace("test", clock())
                        token = current.set(trace)
                        try:
                            await client.post(url + query, json={"input": []})
                            return trace
                        finally:
                            current.reset(token)

                    first = await send()
                    self.assertTrue(first.row["returned_idle"])
                    self.assertNotIn("pool_events", first.row)
                    if lifetime == 60:
                        reused = await send()
                        self.assertTrue(reused.row["reused"])
                        self.assertGreaterEqual(reused.row["connection_idle_ms"], 0)
                        for key in ("age_ms", "last_write_ms", "since_write_ms"):
                            self.assertEqual(
                                reused.row["connection_" + key],
                                reused.row["pool_events"][0][key],
                            )
                        self.assertEqual(
                            reused.row["pool_events"][0]["reason"], "reused"
                        )
                        wires[-1].close()
                    await asyncio.sleep(0.04)
                    missed = await send("?close")
                    self.assertFalse(missed.row["reused"])
                    self.assertFalse(missed.row["returned_idle"])
                    self.assertTrue(missed.row["connection_close"])
                    (event,) = missed.row["pool_events"]
                    self.assertEqual(
                        event["reason"],
                        "idle_readable" if lifetime == 60 else "local_expiry",
                    )
                    self.assertGreater(event["idle_ms"], 20)
                    self.assertGreaterEqual(event["since_write_ms"], event["idle_ms"])
                    self.assertAlmostEqual(
                        event["last_write_ms"] + event["since_write_ms"],
                        event["age_ms"],
                        delta=0.002,
                    )
                    self.assertNotIn("connection_idle_ms", missed.row)
                    missed.request(b'{"input":[]}', "HTTP")
                    self.assertNotIn("pool_events", missed.row)
                    self.assertNotIn("returned_idle", missed.row)
                    self.assertEqual(
                        missed.row["http_attempts"][0]["pool_events"], [event]
                    )

    async def test_proxy_prewarm_only_counts_retained_and_used_socket(self):
        import aiohttp
        from run import prewarm

        from src import codex_socket as ws
        from src.credential_store import CredentialSnapshot

        snap = CredentialSnapshot("local", "fake", "refresh", None, "test", None, None)
        account = SimpleNamespace(snap=snap, source_settings=lambda _: {"proxy": ""})
        p = object.__new__(adapter.ProviderOpenAICodex)

        @asynccontextmanager
        async def client(_):
            yield SimpleNamespace(default_headers={})

        p._source_client = client
        pool = p._socket_pool
        self.addAsyncCleanup(pool.close)
        seen = []

        class Wire:
            closed = False

            async def receive(self):
                await asyncio.Event().wait()

            async def close(self):
                self.closed = True

        async def connect(route):
            seen.append(route)
            return ws._Connection(
                route.source,
                route.owner,
                route.scope,
                Wire(),
                asyncio.get_running_loop().time(),
                tag=route.tag,
            )

        async def send(*args):
            pass

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(adapter.runtime, "get_coordinator", return_value=account)
            )
            stack.enter_context(
                patch.object(
                    ws, "resolve_proxy", return_value="http://proxy.invalid:8080"
                )
            )
            stack.enter_context(
                patch.object(aiohttp.ClientWebSocketResponse, "send_str", send)
            )
            instrument(stack)
            stack.enter_context(patch.object(pool, "_connect", connect))
            result = await prewarm(p, account, "test", "session", 1)
            self.assertTrue(result["sockets"][0]["success"])
            route = seen[-1]
            self.assertEqual(route.proxy, "http://proxy.invalid:8080")
            self.assertEqual(route.tag, adapter.login_tag(snap))
            self.assertEqual(
                route.owner, adapter.digest([route.tag.hex(), route.proxy])
            )
            trace = Trace("test", clock())
            stack.callback(current.reset, current.set(trace))
            conn = pool._find_idle(route)
            self.assertIsNotNone(conn)
            await aiohttp.ClientWebSocketResponse.send_str(conn.ws, "{}")
            self.assertTrue(trace.row["prewarm_hit"])
            await aiohttp.ClientWebSocketResponse.send_str(conn.ws, "{}")
            self.assertFalse(trace.row["prewarm_hit"])
            with patch.object(pool, "_keep", return_value=None):
                result = await prewarm(p, account, "test", "session", 1)
                self.assertFalse(result["sockets"][0]["success"])

    async def test_decoder_controls_share_bytes_and_drain_through_done(self):
        sockets = []
        bodies = []
        events = [
            {"type": "response.created", "response": {"id": "test"}},
            {"type": "response.output_item.added", "item": {"type": "message"}},
            {"type": "response.output_text.delta", "delta": "ok"},
            {
                "type": "response.completed",
                "response": {"id": "test", "output": [], "status": "completed"},
            },
        ]

        async def handle(req):
            sockets.append(req.transport)
            bodies.append(await req.read())
            response = web.StreamResponse(headers={"content-type": "text/event-stream"})
            await response.prepare(req)
            await response.write(
                "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
            )
            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_post("/responses", handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        rows = []
        payload = {"model": "test", "input": [{"role": "user", "content": "fixture"}]}
        for typed in (False, True):
            provider = object.__new__(adapter.ProviderOpenAICodex)
            provider.provider_config = {}
            provider.default_params = ["model", "input", "store"]
            if typed:
                typed_events(provider)
            async with AsyncOpenAI(
                api_key="test",
                max_retries=0,
                base_url=f"http://127.0.0.1:{runner.addresses[0][1]}",
                http_client=httpx.AsyncClient(trust_env=False),
            ) as client:
                for _ in range(2):
                    with ExitStack() as stack:
                        instrument(stack)
                        trace = Trace("chat", clock())
                        stack.callback(current.reset, current.set(trace))
                        trace.decoded = Mock(wraps=trace.decoded)
                        async for response in provider._query_stream(
                            client, payload, None, request_max_retries=1
                        ):
                            if response.is_chunk and response.completion_text:
                                trace.callback("text", response.completion_text)
                        self.assertIsInstance(
                            trace.decoded.call_args_list[2].args[0],
                            ResponseTextDeltaEvent if typed else dict,
                        )
                        rows.append(trace.finish())
            self.assertIs(sockets[-1], sockets[-2])
        self.assertEqual(len(set(bodies)), 1)
        self.assertEqual([r["reused"] for r in rows], [False, True, False, True])
        for row in rows:
            self.assertEqual(row["sse_control_version"], 2)
            self.assertEqual((row["sends"], row["dispatches"]), (1, 1))
            self.assertEqual("connect_ms" in row, not row["reused"])
            self.assertNotIn("tls_ms", row)
            self.assertNotIn("proxy_connect_ms", row)
            times = [
                row[k + "_ms"]
                for k in (
                    "http_dispatch",
                    "sent",
                    "headers",
                    "created",
                    "first_item",
                    "first_content",
                    "first_text",
                    "provider_text",
                    "terminal",
                    "drain_start",
                    "http_eof",
                    "drain_end",
                    "elapsed",
                )
            ]
            self.assertEqual(times, sorted(times))
            for field, start, end in (
                ("dispatch_to_sent_ms", "http_dispatch_ms", "sent_ms"),
                ("sent_to_headers_ms", "sent_ms", "headers_ms"),
                ("headers_to_text_ms", "headers_ms", "first_text_ms"),
                ("text_to_provider_ms", "first_text_ms", "provider_text_ms"),
            ):
                self.assertAlmostEqual(row[field], row[end] - row[start], places=3)
            self.assertLessEqual(row["drain_ms"], row["terminal_tail_ms"])
            self.assertEqual(row["first_content_ms"], row["first_text_ms"])

    def test_content_distinguishes_reasoning_tool_and_visible_text(self):
        trace = Trace("chat", clock())
        trace.now = iter(range(1, 10)).__next__
        trace.decoded({"type": "response.created"})
        trace.decoded(
            {"type": "response.output_item.added", "item": {"type": "reasoning"}}
        )
        trace.decoded({"type": "response.output_text.delta", "delta": " "})
        self.assertNotIn("first_content_ms", trace.row)
        trace.decoded(
            {"type": "response.reasoning_summary_text.delta", "delta": "secret"}
        )
        trace.decoded(
            {"type": "response.output_item.added", "item": {"type": "function_call"}}
        )
        trace.decoded({"type": "response.function_call_arguments.delta", "delta": "{}"})
        trace.decoded({"type": "response.output_text.delta", "delta": "ok"})
        trace.callback("text", "ok")
        row = trace.finish()
        self.assertEqual(row["first_item_ms"], 2)
        self.assertEqual(row["first_reasoning_item_ms"], 2)
        self.assertEqual(row["first_content_ms"], 4)
        self.assertEqual(row["first_reasoning_ms"], 4)
        self.assertEqual(row["first_tool_ms"], 5)
        self.assertEqual(row["useful_ms"], 6)
        self.assertEqual(row["first_text_ms"], 7)
        self.assertEqual(row["provider_text_ms"], 8)
        self.assertNotIn("secret", json.dumps(row))

    def test_tool_or_refusal_can_be_first_content_without_text(self):
        for event in (
            {"type": "response.output_item.added", "item": {"type": "function_call"}},
            {
                "type": "response.output_item.added",
                "item": {"type": "custom_tool_call"},
            },
            {"type": "response.custom_tool_call_input.delta", "delta": "value"},
            {"type": "response.refusal.delta", "delta": "refused"},
            {"type": "response.reasoning.delta", "delta": "summary"},
        ):
            with self.subTest(event=event["type"]):
                trace = Trace("chat", clock())
                trace.decoded(event)
                self.assertIn("first_content_ms", trace.row)
                self.assertNotIn("first_text_ms", trace.row)
                self.assertNotIn("useful_ms", trace.row)


class ProxyTimingTests(unittest.IsolatedAsyncioTestCase):
    """Drive the installed HTTPX/httpcore stack on a synthetic wire."""

    async def send(self, proxy, failure=None, *, trace=None):
        trace = trace or Trace("chat", clock())
        writes = []

        class Wire(httpcore.AsyncMockStream):
            async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                phase = (
                    "proxy_tls"
                    if proxy and proxy.startswith("https:") and not writes
                    else "tls"
                )
                if failure == phase:
                    raise httpcore.ConnectTimeout("sensitive-error")
                return self

            async def write(self, buffer, timeout=None):
                if buffer.startswith((b"CONNECT ", b"POST ")):
                    writes.append(buffer.split(b" ", 1)[0])
                if failure == "send_headers" and buffer.startswith(b"POST "):
                    raise httpcore.WriteTimeout("sensitive-error")
                if failure == "send_body" and buffer == b"{}":
                    raise httpcore.WriteTimeout("sensitive-error")

        responses = []
        if proxy:
            status = b"407 Denied" if failure == "proxy_connect" else b"200 OK"
            responses.append(b"HTTP/1.1 " + status + b"\r\n\r\n")
        if failure != "headers":
            responses.append(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        wire = Wire(responses)
        with ExitStack() as stack:
            instrument(stack)
            stack.callback(current.reset, current.set(trace))
            stack.enter_context(
                patch.object(
                    AutoBackend,
                    "connect_tcp",
                    return_value=wire,
                    side_effect=httpcore.ConnectTimeout("sensitive-error")
                    if failure == "connect"
                    else None,
                )
            )
            async with httpx.AsyncClient(proxy=proxy, trust_env=False) as client:
                try:
                    await client.post("https://origin.invalid/responses", content=b"{}")
                except httpx.TransportError:
                    self.assertIsNotNone(failure)
                else:
                    self.assertIsNone(failure)
                    trace.row["success"] = True
        return trace, writes

    async def test_connect_and_outer_tls_never_count_as_origin_post(self):
        for scheme in ("http", "https"):
            for stage in ("tls", "proxy_connect", None):
                with self.subTest(scheme=scheme, stage=stage):
                    trace, writes = await self.send(
                        scheme + "://proxy.invalid:8899", stage
                    )
                    row = trace.finish()
                    self.assertEqual(
                        writes, [b"CONNECT"] if stage else [b"CONNECT", b"POST"]
                    )
                    self.assertEqual(row["dispatches"], 1)
                    self.assertEqual(row["sends"], int(not stage))
                    self.assertFalse(row["interrupted"])
                    self.assertIn("proxy_connect_ms", row)
                    self.assertEqual(
                        row["proxy_status"], 407 if stage == "proxy_connect" else 200
                    )
                    self.assertEqual("proxy_tls_ms" in row, scheme == "https")
                    for field in (
                        "send_headers_ms",
                        "send_start_ms",
                        "sent_ms",
                        "headers_ms",
                        "tls_ms",
                        "status",
                        "reused",
                    ):
                        self.assertEqual(field in row, stage is None, field)
                    if stage:
                        self.assertEqual(row["failed_phase"], stage)
                        self.assertEqual(row["network_reads"], [])
                    else:
                        self.assertLessEqual(row["tls_end_ms"], row["send_headers_ms"])
                        self.assertLessEqual(row["sent_ms"], row["headers_ms"])
                    self.assertNotIn("invalid", json.dumps(row))
                    self.assertNotIn("sensitive", json.dumps(row))

    async def test_http_failure_boundaries_and_direct_tls(self):
        for stage in (
            "connect",
            "proxy_tls",
            "tls",
            "send_headers",
            "send_body",
            "headers",
            None,
        ):
            with self.subTest(stage=stage):
                proxy = "https://proxy.invalid" if stage == "proxy_tls" else None
                trace, _ = await self.send(proxy, stage)
                row = trace.finish()
                self.assertEqual("sent_ms" in row, stage in ("headers", None))
                self.assertEqual(row["interrupted"], stage == "headers")
                self.assertEqual(
                    "tls_ms" in row, stage not in ("connect", "tls", "proxy_tls")
                )
                self.assertNotIn("proxy_connect_ms", row)
                self.assertEqual(row.get("failed_phase"), stage)
                if stage in ("tls", "proxy_tls"):
                    self.assertIn("failed_" + stage + "_ms", row)
                    self.assertNotIn("tls_end_ms", row)

    async def test_proxy_and_origin_on_the_same_host_keep_separate_tls_timings(self):
        for stage in ("proxy_tls", "tls", None):
            with self.subTest(stage=stage):
                trace, _ = await self.send("https://origin.invalid:8899", stage)
                row = trace.finish()
                self.assertEqual(row.get("failed_phase"), stage)
                self.assertEqual("proxy_tls_ms" in row, stage != "proxy_tls")
                self.assertEqual("tls_ms" in row, stage is None)
                self.assertEqual("sent_ms" in row, stage is None)

    async def test_failed_tcp_and_pool_wait_belong_only_to_that_http_attempt(self):
        trace = Trace("chat", clock())
        loop = asyncio.get_running_loop()
        with ExitStack() as stack:
            stack.enter_context(patch.object(loop, "sock_connect", AsyncMock()))
            stack.enter_context(patch.object(loop, "getaddrinfo", AsyncMock()))
            stack.enter_context(
                patch.object(AsyncPoolRequest, "wait_for_connection", AsyncMock())
            )
            instrument(stack)
            stack.callback(current.reset, current.set(trace))
            trace.request(b"{}", "HTTP")
            await loop.getaddrinfo("fixture.invalid", 443)
            await loop.sock_connect(None, None)
            await AsyncPoolRequest.wait_for_connection(None)
            trace.request(b"{}", "HTTP")
            for k in ("tcp_ms", "dns_ms", "pool_wait_ms"):
                self.assertNotIn(k, trace.row)
                self.assertIn(k, trace.row["http_attempts"][0])
            await AsyncPoolRequest.wait_for_connection(None)
            self.assertEqual(
                trace.row["http_attempts"][1],
                {"pool_wait_ms": trace.row["pool_wait_ms"]},
            )

    async def test_ws_upgrade_failure_never_publishes_proxy_tls_as_origin(self):
        trace = Trace("chat", clock())
        protocol = asyncio.sslproto.SSLProtocol

        async def open_socket(_self, _route):
            fake = SimpleNamespace()
            protocol._start_handshake(fake)
            protocol._on_handshake_complete(fake, None)
            protocol._start_handshake(fake)
            protocol._on_handshake_complete(fake, ConnectionError())
            raise ConnectionError("target unavailable")

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(protocol, "_start_handshake", lambda *_: None)
            )
            stack.enter_context(
                patch.object(protocol, "_on_handshake_complete", lambda *_: None)
            )
            stack.enter_context(
                patch.object(adapter.SocketPool, "_connect", open_socket)
            )
            instrument(stack)
            stack.callback(current.reset, current.set(trace))
            with self.assertRaises(ConnectionError):
                await adapter.SocketPool()._connect(None)
        self.assertNotIn("tls_handshake_ms", trace.row)
        self.assertNotIn("tls_end_ms", trace.row)

    async def test_rejected_http_body_and_eof_do_not_transfer_to_a_retry(self):
        trace = Trace("chat", clock())
        wire = httpcore.AsyncMockStream(
            [b"HTTP/1.1 503 Unavailable\r\nContent-Length: 2\r\n\r\n{}"]
        )
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(AutoBackend, "connect_tcp", return_value=wire)
            )
            instrument(stack)
            stack.callback(current.reset, current.set(trace))
            async with (
                httpx.AsyncClient(trust_env=False) as client,
                client.stream(
                    "POST", "https://origin.invalid/responses", content=b"{}"
                ) as response,
            ):
                await response.aread()
        self.assertFalse(trace.finish()["interrupted"])
        self.assertIn("http_eof_ms", trace.row)
        trace, _ = await self.send("http://proxy.invalid", "tls", trace=trace)
        row = trace.finish()
        self.assertEqual(row["http_attempts"][0]["status"], 503)
        for key in (
            "http_eof_ms",
            "first_read_ms",
            "first_raw_ms",
            "headers_ms",
            "sent_ms",
        ):
            self.assertIn(key, row["http_attempts"][0])
            self.assertNotIn(key, row)

    async def test_retry_cannot_borrow_a_prior_attempts_timestamps(self):
        first, _ = await self.send(None, "headers")
        trace, _ = await self.send("http://proxy.invalid", "tls", trace=first)
        row = trace.finish()
        self.assertEqual((row["dispatches"], row["sends"], row["retries"]), (2, 1, 1))
        self.assertEqual(
            [a["failed_phase"] for a in row["http_attempts"]], ["headers", "tls"]
        )
        self.assertIn("sent_ms", row["http_attempts"][0])
        self.assertNotIn("sent_ms", row)
        self.assertNotIn("tls_ms", row)
        self.assertFalse(row["interrupted"])

    async def test_retry_after_failed_connect_skips_cross_attempt_stages(self):
        trace, _ = await self.send("https://proxy.invalid", "tls")
        trace, _ = await self.send(None, trace=trace)
        trace.row["created_ms"] = trace.now()
        row = trace.finish()
        self.assertEqual((row["dispatches"], row["sends"], row["retries"]), (2, 1, 1))
        self.assertNotIn("failed_phase", row)
        self.assertNotIn("proxy_connect_ms", row)
        self.assertNotIn("sent_to_created_ms", row)
        self.assertNotIn("dispatch_to_sent_ms", row)
        self.assertNotIn("sent_to_headers_ms", row)
        self.assertEqual(row["http_attempts"][0]["failed_phase"], "tls")

    async def test_sse_retry_resets_prior_attempt_events_and_clocks(self):
        trace = Trace("chat", clock())
        trace.request(b"{}", "HTTP")
        trace.network(b"data: {}\n\n")
        trace.decoded(
            {"type": "response.created", "response": {"model": "gpt-6.2-sol"}}
        )
        trace.decoded({"type": "error", "error": {"code": "server_error"}})
        self.assertIn("created_ms", trace.row)
        self.assertEqual(trace.row["terminal"], "error")
        self.assertEqual(len(trace.row["events"]), 2)
        trace.request(b"{}", "HTTP")
        self.assertNotIn("created_ms", trace.row)
        self.assertNotIn("terminal", trace.row)
        self.assertEqual(trace.row["events"], [])
        self.assertEqual(trace.row["network_reads"], [])

    async def test_ws_probe_cleans_dicts_on_send_failure_and_ignores_close_frames(self):
        import aiohttp
        import metrics

        trace = Trace("chat", clock())

        async def broken_send(_self, _data, *_args, **_kwargs):
            raise ConnectionResetError("closed")

        async def close_receive(_self, *_args, **_kwargs):
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=1000)

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(aiohttp.ClientWebSocketResponse, "send_str", broken_send)
            )
            stack.enter_context(
                patch.object(aiohttp.ClientWebSocketResponse, "receive", close_receive)
            )
            instrument(stack)
            stack.callback(current.reset, current.set(trace))
            fake_ws = SimpleNamespace(_response=SimpleNamespace(connection=None))
            with self.assertRaises(ConnectionResetError):
                await aiohttp.ClientWebSocketResponse.send_str(fake_ws, "{}")
            self.assertEqual(metrics.watching, {})
            self.assertEqual(metrics.protocols, {})
            metrics.watching[id(fake_ws)] = trace
            trace.frames.append((12.3, 1))
            await aiohttp.ClientWebSocketResponse.receive(fake_ws)
            self.assertNotIn("first_frame_ms", trace.row)
            self.assertEqual(len(trace.frames), 1)
        self.assertEqual(metrics.watching, {})
        self.assertEqual(metrics.protocols, {})


if __name__ == "__main__":
    unittest.main()
