"""Provider integration with a loopback-only Codex socket and fake OAuth accounts."""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import sys
import unittest
import weakref
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from aiohttp import web
from astrbot.core.agent.tool import FunctionTool, ToolSet
from openai.types.responses import Response
from provider_routing_test import (
    RoutingFixture,
    oauth,
    plugin,
    provider_module,
    runtime,
)

ws = importlib.import_module(f"{plugin.__package__}.src.codex_socket")
USER = {"role": "user", "content": "first"}
ASSISTANT = {"type": "message", "role": "assistant", "content": "ok"}
NEXT = {"role": "user", "content": "second"}
HISTORY = [USER, ASSISTANT, NEXT]


class WebSocketTests(RoutingFixture):
    async def asyncSetUp(self):
        sleep = asyncio.sleep
        await super().asyncSetUp()
        self.enterContext(patch.object(asyncio, "sleep", sleep))
        self.mode = "auto"
        self.incremental = True
        self.enterContext(
            patch.object(
                runtime, "transport_settings", lambda: (self.mode, self.incremental)
            )
        )
        self.enterContext(patch.object(ws, "proxy_bypass", return_value=True))
        # The mock HTTP fallback and the loopback socket must see a stable
        # route even when the host changes its system proxy mid-handshake.
        self.http_proxies = {}
        self.enterContext(
            patch.object(provider_module, "getproxies", return_value=self.http_proxies)
        )
        for source in self.conf["provider_sources"]:
            source["proxy"] = ""
        await self.registry.edit("local", routing_mode="fixed")
        self.pool = self.provider._socket_pool
        self.upgrades = []
        self.handshakes = []
        self.replies = []
        self.messages = []
        self.opened = asyncio.Event()
        self.release = asyncio.Event()
        self.sockets = []
        self.handshake_headers = {}
        app = web.Application()
        app.router.add_get("/responses", self.serve)
        server = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
        await server.setup()
        self.addAsyncCleanup(server.cleanup)
        self.addAsyncCleanup(self.pool.close)
        self.addCleanup(self.release.set)
        await web.TCPSite(server, "127.0.0.1", 0).start()
        url = f"ws://127.0.0.1:{server.addresses[0][1]}/responses"
        self.enterContext(patch.object(ws, "_URL", url))

    async def serve(self, request):
        self.upgrades.append(request.headers)
        if self.handshakes:
            status = self.handshakes.pop(0)
            if status == 302:
                raise web.HTTPFound("/responses")
            if status != 101:
                return web.Response(status=status)
        socket = web.WebSocketResponse()
        socket.headers.update(self.handshake_headers)
        self.sockets.append(socket)
        await socket.prepare(request)
        try:
            async for msg in socket:
                if msg.type != web.WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                self.messages.append(data)
                self.opened.set()
                case = self.replies.pop(0) if self.replies else "ok"
                if isinstance(case, list):
                    for frame in case:
                        await socket.send_json(frame)
                    continue
                if case == "closed":
                    break
                if case in ("large", "hold_large"):
                    if case == "hold_large":
                        await self.release.wait()
                    await socket.close(code=1009)
                    break
                if case == "malformed":
                    await socket.send_str("not-json")
                    break
                if case == "no_created":
                    await socket.send_json(
                        {"type": "response.output_text.delta", "delta": "discard"}
                    )
                    break
                if case == "miss":
                    await socket.send_json(
                        {
                            "type": "error",
                            "error": {"code": "previous_response_not_found"},
                        }
                    )
                    continue
                if case == "limit":
                    await socket.send_json(
                        {
                            "type": "error",
                            "status": 429,
                            "error": {"code": "rate_limit_exceeded"},
                        }
                    )
                    continue
                if case == "refused":
                    await socket.send_json(
                        {
                            "type": "error",
                            "status": 426,
                            "error": {"code": "upgrade_required"},
                        }
                    )
                    continue
                if case == "wait":
                    await self.release.wait()
                rid = f"r{len(self.messages)}"
                header = {
                    "id": rid,
                    "model": "another-model"
                    if case == "wrong_model"
                    else data["model"],
                    "previous_response_id": "wrong"
                    if case == "wrong"
                    else data.get("previous_response_id"),
                }
                created = {"type": "response.created", "response": header}
                if case == "same_parent":
                    header["id"] = data["previous_response_id"]
                if case == "conflicting_id":
                    created["response_id"] = "unrelated"
                await socket.send_json(created)
                if case == "after_created":
                    await socket.close(code=1009)
                    break
                if case == "stale":
                    await socket.send_json(
                        {
                            "type": "response.output_text.delta",
                            "response_id": "other",
                            "delta": "discard",
                        }
                    )
                    break
                if case in ("tool", "preview_cut"):
                    item = {
                        "type": "function_call",
                        "name": "card",
                        "id": "item",
                        "call_id": "call",
                        "arguments": "",
                    }
                    await socket.send_json(
                        {
                            "type": "response.output_item.added",
                            "item": item,
                            "output_index": 0,
                        }
                    )
                    for text in ('{"n":', "1}"):
                        await socket.send_json(
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": "item",
                                "delta": text,
                            }
                        )
                    if case == "preview_cut":
                        await socket.send_json({"type": "error", "status": 503})
                        break
                    await socket.send_json(
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": "item",
                            "arguments": '{"n":1}',
                        }
                    )
                    output = []
                else:
                    if case == "reasoning":
                        await socket.send_json(
                            {
                                "type": "response.reasoning_summary_text.delta",
                                "delta": "thought",
                            }
                        )
                    await socket.send_json(
                        {"type": "response.output_text.delta", "delta": "ok"}
                    )
                    if case == "partial":
                        break
                    if case == "hold_chunk":
                        await self.release.wait()
                    output = [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ]
                response = {
                    **header,
                    "status": "completed",
                    "output": output,
                    "usage": {
                        "input_tokens": 42,
                        "output_tokens": 8,
                        "input_tokens_details": {"cached_tokens": 20},
                    },
                }
                if case == "changed_parent":
                    response["previous_response_id"] = "unexpected"
                await socket.send_json(
                    {"type": "response.completed", "response": response}
                )
        except ConnectionError:
            pass
        finally:
            await socket.close()
        return socket

    async def ask(
        self,
        items=None,
        *,
        session="room",
        conversation="turns",
        model="test-model",
        tools=None,
        attempts=3,
    ):
        async with aclosing(
            self.provider._stream_with_current_credentials(
                {
                    "model": model,
                    "input": items or [USER],
                    "prompt_cache_key": "same-cache-key",
                },
                tools,
                conversation_id=conversation,
                session_scope=provider_module._session_scope(session, conversation),
                request_max_retries=attempts,
            )
        ) as responses:
            return [r async for r in responses]

    async def public(self, **kwargs):
        async with aclosing(
            self.provider.text_chat_stream(prompt="first", session_id="s", **kwargs)
        ) as stream:
            return [r async for r in stream]

    async def test_reuse_incremental_then_modified_history(self):
        first = await self.ask()
        self.assertIsInstance(first[-1].raw_completion, Response)
        self.assertEqual(first[-1].raw_completion.output[0].content[0].text, "ok")
        await self.ask(HISTORY)
        await self.ask([{**USER, "content": "edit"}, ASSISTANT, NEXT])
        self.assertEqual(len(self.upgrades), 1)
        headers = self.upgrades[0]
        self.assertEqual(headers["openai-beta"], "responses_websockets=2026-02-06")
        self.assertEqual(headers["session-id"], "same-cache-key")
        self.assertEqual(headers["thread-id"], "same-cache-key")
        self.assertEqual(headers["chatgpt-account-id"], "a")
        self.assertTrue(headers["authorization"].startswith("Bearer "))
        self.assertEqual(self.messages[1]["input"], [NEXT])
        self.assertEqual(self.messages[1]["previous_response_id"], "r1")
        self.assertNotIn("previous_response_id", self.messages[2])
        self.assertEqual(len(self.messages[2]["input"]), 3)
        for data in self.messages:
            self.assertEqual(data["type"], "response.create")
            self.assertFalse(data["store"])
            self.assertTrue(data["stream"])

    async def test_miss_resends_full_once_on_another_socket(self):
        self.replies = ["ok", "miss", "ok"]
        await self.ask()
        self.assertEqual((await self.ask(HISTORY))[-1].completion_text, "ok")
        self.assertEqual(len(self.upgrades), 2)
        self.assertEqual(self.messages[-1]["input"], HISTORY)
        self.assertNotIn("previous_response_id", self.messages[-1])

    async def test_continuation_checks_returned_model_and_terminal_parent(self):
        for case in ("wrong_model", "changed_parent", "same_parent"):
            with self.subTest(case=case):
                self.replies = ["ok", case]
                await self.ask()
                with self.assertRaises(ws.StreamInterrupted):
                    await self.ask(HISTORY)
                self.assertIn("previous_response_id", self.messages[-1])
                self.assertFalse(self.requests)
                self.assertFalse(self.pool._idle)

    async def test_continuation_miss_respects_budget(self):
        self.replies = ["ok", "miss"]
        await self.ask()
        with self.assertRaises(ws.ContinuationMiss):
            await self.ask(HISTORY, attempts=1)
        self.assertEqual(len(self.messages), 2)
        self.assertFalse(self.pool._idle)

    async def test_late_errors_on_a_reused_socket_cannot_replay_or_change_accounts(
        self,
    ):
        await self.registry.edit("local", routing_mode="auto")
        for incremental, frame in (
            (False, {"type": "error", "response_id": "r1", "status": 503}),
            (
                True,
                {
                    "type": "response.failed",
                    "response": {
                        "id": "r1",
                        "status": "failed",
                        "error": {"code": "usage_limit_reached"},
                    },
                },
            ),
            (
                True,
                {
                    "type": "error",
                    "error": {
                        "response_id": "r1",
                        "code": "previous_response_not_found",
                    },
                },
            ),
            (False, {"type": "error", "status": 413, "response_id": "unknown"}),
            (True, {"type": "error", "response_id": "r1", "status": 401}),
        ):
            with self.subTest(frame=frame):
                self.incremental = incremental
                self.pool._failures.clear()
                before = len(self.messages)
                self.replies = ["ok", [frame]]
                await self.ask()
                with self.assertRaises(ws.StreamInterrupted):
                    await self.ask(HISTORY)
                self.assertEqual(len(self.messages), before + 2)
                self.assertFalse(self.pool._idle or self.pool._active or self.requests)
                self.assertEqual(
                    self.coordinator.account_view("local")["status"], "ready"
                )
                self.usage.assert_not_awaited()
                self.refresh.assert_not_awaited()
        self.assertTrue(all(h["originator"] == "local" for h in self.upgrades))

    async def test_stale_nested_error_after_created_is_terminal(self):
        self.replies = [
            [
                {"type": "response.created", "response": {"id": "new"}},
                {"type": "error", "status": 503, "error": {"response_id": "old"}},
            ]
        ]
        result = await self.public()
        self.assert_interrupted_stream(result)
        self.assertEqual(len(self.messages), 1)
        self.assertFalse(self.requests)

    async def test_reused_full_request_cannot_accept_the_last_response_again(self):
        self.incremental = False
        self.replies = [
            "ok",
            [
                {"type": "response.created", "response": {"id": "r1"}},
                {"type": "response.output_text.delta", "delta": "stale"},
                {
                    "type": "response.completed",
                    "response": {"id": "r1", "status": "completed", "output": []},
                },
            ],
        ]
        await self.public()
        self.assert_interrupted_stream(await self.public())
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(len(self.upgrades), 1)
        self.assertFalse(self.pool._idle or self.requests)

    async def test_code_only_service_errors_obey_the_same_retry_budget_as_http(self):
        with patch.object(provider_module.asyncio, "sleep", return_value=None):
            for error in (
                {"type": "error", "error": {"code": "server_error"}},
                {"type": "error", "code": "overloaded"},
                {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "error": {"code": "service_unavailable"},
                    },
                },
                {"type": "error", "status": 503, "error": {"code": "server_error"}},
            ):
                with self.subTest(error=error):
                    start = len(self.messages)
                    self.replies = [[error], "ok"]
                    result = await self.ask(attempts=2)
                    self.assertEqual(result[-1].completion_text, "ok")
                    self.assertEqual(len(self.messages), start + 2)
                    self.assertEqual(self.messages[-2], self.messages[-1])
                    self.assertFalse(self.requests)
            self.replies = [
                [{"type": "error", "error": {"code": "internal_server_error"}}]
            ]
            with self.assertRaises(RuntimeError) as caught:
                await self.ask(attempts=1)
            self.assertEqual(oauth.classify_codex_error(caught.exception), "temporary")

    async def test_hosted_snapshot_precedes_socket_retry_and_http_fallback(self):
        with patch.object(provider_module.asyncio, "sleep", return_value=None):
            for status, code in ((503, "server_error"), (413, "payload_too_large")):
                with self.subTest(status=status):
                    self.replies = [
                        [
                            {
                                "type": "response.failed",
                                "status": status,
                                "response": {
                                    "status": "failed",
                                    "output": [
                                        {
                                            "type": "image_generation_call",
                                            "status": "completed",
                                        }
                                    ],
                                    "error": {"code": code},
                                },
                            }
                        ]
                    ]
                    before = len(self.messages)
                    self.assert_interrupted_stream(
                        await self.public(request_max_retries=2)
                    )
                    self.assertEqual(len(self.messages), before + 1)
                    self.assertFalse(self.requests)

    async def test_hosted_socket_error_snapshot_still_cools_exhausted_account(self):
        await self._check_hosted_quota("error", nested=True)

    async def test_hosted_socket_failure_keeps_top_level_quota_error(self):
        await self._check_hosted_quota("response.failed", nested=False)

    async def test_hosted_socket_failure_keeps_quota_http_status(self):
        await self._check_hosted_quota(
            "response.failed", nested=True, message_only=True
        )

    async def _check_hosted_quota(self, kind, *, nested, message_only=False):
        await self.registry.edit("local", routing_mode="auto")
        response = {"output": [{"type": "web_search_call", "status": "completed"}]}
        event = {"type": kind, "status": 429, "response": response}
        target = response if nested else event
        target["error"] = {"message" if message_only else "code": "usage_limit_reached"}
        self.replies = [[event]]
        self.assert_interrupted_stream(await self.public(request_max_retries=4))
        self.assertEqual(len(self.messages), 1)
        self.assertFalse(self.requests)
        self.usage.assert_awaited_once()
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")

    async def test_unknown_and_explicit_client_errors_do_not_retry(self):
        for error in (
            {
                "type": "error",
                "error": {"code": "invalid_request_error", "message": "try again"},
            },
            {"type": "error", "status": 400, "error": {"code": "server_error"}},
        ):
            with self.subTest(error=error):
                start = len(self.messages)
                self.replies = [[error]]
                with self.assertRaises(RuntimeError) as caught:
                    await self.ask()
                self.assertEqual(oauth.classify_codex_error(caught.exception), "other")
                self.assertEqual(len(self.messages), start + 1)
                self.assertFalse(self.requests)

    async def test_unobserved_arguments_allow_ws_quota_failover(self):
        await self.registry.edit("local", routing_mode="auto")
        tools = ToolSet(
            tools=[FunctionTool(name="lookup", description="Lookup", parameters={})]
        )
        self.replies = [
            [
                {"type": "response.created", "response": {"id": "r1"}},
                {
                    "type": "response.output_item.added",
                    "item": {
                        "type": "function_call",
                        "name": "lookup",
                        "id": "f",
                        "call_id": "c",
                        "arguments": "",
                    },
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "f",
                    "delta": '{"x":',
                },
                {
                    "type": "error",
                    "status": 429,
                    "response_id": "r1",
                    "error": {"code": "usage_limit_reached"},
                },
            ],
            "ok",
        ]
        result = await self.public(func_tool=tools, request_max_retries=4)
        self.assertEqual(result[-1].completion_text, "ok")
        self.assertFalse(result[-1].tools_call_ids)
        self.assertEqual([h["originator"] for h in self.upgrades], ["local", "other"])
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")
        self.usage.assert_awaited_once()

    async def test_isolation_even_with_identical_cache_key(self):
        await self.ask()
        await self.ask(HISTORY, session="other")
        await self.ask(HISTORY, conversation="edited")
        await self.ask(HISTORY, model="other-model")
        await self.ask(HISTORY, session=None)
        await self.ask(HISTORY, session=None)
        self.provider._source_id = "other"
        await self.ask(HISTORY)
        self.assertEqual(self.upgrades[-1]["chatgpt-account-id"], "b")
        self.assertEqual(len(self.upgrades), 7)
        self.assertTrue(all("previous_response_id" not in msg for msg in self.messages))

    async def test_parallel_generation_does_not_wait_or_share_a_read(self):
        self.replies = ["wait", "ok"]
        task = asyncio.create_task(self.ask())
        try:
            async with asyncio.timeout(3):
                await self.opened.wait()
                self.assertEqual((await self.ask())[-1].completion_text, "ok")
            self.assertFalse(task.done())
            self.assertEqual(len(self.sockets), 2)
        finally:
            self.release.set()
            await task
        self.assertEqual(len(self.pool._idle), 2)

    async def test_group_members_never_share_a_socket_or_parent(self):
        event = SimpleNamespace(
            unified_msg_origin="group",
            get_sender_id=lambda: "member1",
            get_extra=lambda name: None,
        )
        context = provider_module.bot_citations.event_context
        token = context.set(event)
        try:
            await self.ask()
            event.get_sender_id = lambda: "member2"
            await self.ask(HISTORY)
            event.get_sender_id = lambda: "member1"
            await self.ask(HISTORY)
        finally:
            context.reset(token)
        self.assertEqual(len(self.upgrades), 2)
        self.assertEqual(self.messages[1]["input"], HISTORY)
        self.assertNotIn("previous_response_id", self.messages[1])
        self.assertEqual(self.messages[2]["previous_response_id"], "r1")
        self.assertEqual(self.messages[2]["input"], [NEXT])

    async def test_rotation_during_handshake_prevents_dispatch(self):
        connect = self.pool._connect

        async def rotate(route):
            conn = await connect(route)
            self.login["access_token"] += "-new"
            return conn

        with (
            patch.object(self.pool, "_connect", rotate),
            self.assertRaises(provider_module.CredentialSourceError),
        ):
            await self.ask()
        self.assertFalse(self.messages or self.requests)
        self.assertFalse(self.pool._idle or self.pool._active)
        await self.ask(HISTORY)
        self.assertEqual(len(self.upgrades), 2)
        self.assertNotEqual(
            self.upgrades[0]["authorization"], self.upgrades[1]["authorization"]
        )
        self.assertEqual(self.messages[0]["input"], HISTORY)

    async def test_proxy_change_during_upgrade_blocks_both_sends(self):
        connect = self.pool._connect

        async def change_route(route):
            conn = await connect(route)
            self.http_proxies["https"] = "http://replacement.invalid:8080"
            return conn

        with (
            patch.object(self.pool, "_connect", change_route),
            self.assertRaises(provider_module.CredentialSourceError),
        ):
            await self.ask()
        self.assertFalse(self.messages or self.requests)
        self.assertFalse(self.pool._idle or self.pool._active)
        await self.ask(HISTORY)
        self.assertEqual(len(self.upgrades), 2)
        self.assertEqual(self.messages[0]["input"], HISTORY)

    async def test_uncertain_write_never_replays_or_switches_accounts(self):
        await self.registry.edit("local", routing_mode="auto")
        send = ws.aiohttp.ClientWebSocketResponse.send_str

        async def lose_ack(socket, message):
            await send(socket, message)
            await asyncio.wait_for(self.opened.wait(), 3)
            raise ConnectionResetError("synthetic connection reset")

        self.replies = ["wait"]
        with patch.object(ws.aiohttp.ClientWebSocketResponse, "send_str", lose_ack):
            result = await self.public()
        self.assert_interrupted_stream(result)
        self.assertEqual(len(self.upgrades), 1)
        self.assertEqual(len(self.messages), 1)
        self.assertFalse(self.requests or self.pool._active or self.pool._idle)

    async def test_routing_deadline_during_socket_write_blocks_fallback(self):
        await self.registry.edit("local", routing_mode="auto")
        send = ws.aiohttp.ClientWebSocketResponse.send_str

        async def drain(socket, message):
            await send(socket, message)
            await self.opened.wait()
            await asyncio.Event().wait()

        self.replies = ["wait"]
        with (
            patch.object(ws.aiohttp.ClientWebSocketResponse, "send_str", drain),
            patch.object(provider_module, "ROUTING_TIMEOUT_SECONDS", 0.6),
        ):
            self.assert_interrupted_stream(await self.public())
        self.assertEqual(len(self.messages), 1)
        self.assertFalse(self.requests or self.pool._active or self.pool._idle)

    async def test_shutdown_during_upgrade_does_not_start_http(self):
        async def stop(route):
            await self.pool.close()
            raise ws.SocketUnavailable("Upgrade cancelled during shutdown.")

        with (
            patch.object(self.pool, "_connect", stop),
            self.assertRaises(ws.SocketUnavailable),
        ):
            await self.ask()
        self.assertFalse(self.messages or self.requests or self.pool._idle)

    async def test_midflight_refresh_only_rotation_does_not_restore_old_socket(self):
        self.replies = ["wait"]
        task = asyncio.create_task(self.ask())
        try:
            async with asyncio.timeout(3):
                await self.opened.wait()
                self.login["refresh_token"] += "-rotated"
                await self.ask()
        finally:
            self.release.set()
            await task
        self.assertEqual(len(self.pool._idle), 1)
        self.assertEqual(next(iter(self.pool._idle)).owner, self.pool._owners["local"])
        self.assertEqual(len(self.upgrades), 2)
        self.assertEqual(next(iter(self.pool._idle)).tag, self.pool._tags["local"])
        await self.ask()
        self.assertEqual(len(self.upgrades), 2)

    async def test_retained_provider_after_transport_restart(self):
        await self.ask()
        await self.coordinator.close_transports()
        self.coordinator.http_transports = provider_module.TransportPool()
        await self.ask()
        self.assertIsNot(self.provider._socket_pool, self.pool)
        self.assertEqual(len(self.upgrades), 2)

    async def test_retained_provider_after_coordinator_replacement(self):
        await self.ask()
        other = copy.copy(self.coordinator)
        other.http_transports = provider_module.TransportPool()
        other._socket_pools = weakref.WeakSet()
        self.addAsyncCleanup(other.close_transports)
        with patch.object(runtime, "get_coordinator", return_value=other):
            await self.ask()
            self.assertTrue(self.pool._closed)
            await self.coordinator.close_transports()
            await self.ask()
            self.assertEqual(len(self.upgrades), 2)
            self.assertFalse(self.provider._socket_pool._closed)

    async def test_forget_removes_login_digest(self):
        snapshot = self.coordinator.read_snapshot("local")
        self.assertEqual(
            self.coordinator._identities["local"], provider_module.login_tag(snapshot)
        )
        self.login["refresh_token"] += "-new"
        self.coordinator.read_snapshot("local")
        self.assertIn("local", self.coordinator._stale_transports)
        self.coordinator.forget("local")
        self.assertNotIn("local", self.coordinator._identities)
        self.assertNotIn("local", self.coordinator._stale_transports)

    async def test_worker_thread_socket_cleanup(self):
        await self.ask()
        conn = next(iter(self.pool._idle))
        client = self.pool._client
        await asyncio.to_thread(self.pool.schedule_close)
        async with asyncio.timeout(2):
            while not client.closed or not conn.ws.closed:
                await asyncio.sleep(0.005)
        self.assertIsNone(conn.pending)
        self.assertFalse(self.pool._idle)

    async def test_midflight_rotation_does_not_restore_old_socket(self):
        self.replies = ["wait"]
        task = asyncio.create_task(self.ask())
        try:
            async with asyncio.timeout(3):
                await self.opened.wait()
                self.login["access_token"] += "-rotated"
                await self.ask()
        finally:
            self.release.set()
            await task
        self.assertEqual(len(self.pool._idle), 1)
        self.assertEqual(next(iter(self.pool._idle)).owner, self.pool._owners["local"])
        self.assertEqual(len(self.upgrades), 2)
        self.assertNotEqual(
            self.upgrades[0]["authorization"], self.upgrades[1]["authorization"]
        )

    async def test_http_after_ws_rotation_retires_without_proxy_lookup(self):
        with patch.object(ws, "resolve_proxy", wraps=ws.resolve_proxy) as resolve:
            await self.ask()
            resolve.assert_called_once()
            self.mode = "http_sse"
            self.login["refresh_token"] += "-new"
            await self.ask()
            self.assertFalse(self.pool._idle)
            resolve.assert_called_once()
            self.mode = "auto"
            await self.ask()
            self.assertEqual(len(self.upgrades), 2)

    async def test_http_only_and_incremental_opt_out(self):
        self.mode = "http_sse"
        await self.ask()
        self.assertEqual(self.requested(), ["local"])
        self.assertFalse(self.upgrades)
        self.mode = "websocket"
        self.incremental = False
        await self.ask()
        await self.ask(HISTORY)
        self.assertEqual(len(self.upgrades), 1)
        self.assertNotIn("previous_response_id", self.messages[-1])
        self.assertIsNone(next(iter(self.pool._idle)).previous)

    async def test_handshake_redirect_cooldown_and_strict_mode(self):
        self.handshakes = [302, 426, 403]
        for _ in range(3):
            await self.ask()
        self.assertEqual(self.requested(), ["local"] * 3)
        self.assertEqual(len(self.upgrades), 2)
        self.mode = "websocket"
        with self.assertRaises(ws.SocketUnavailable):
            await self.ask()
        self.assertEqual(len(self.upgrades), 3)
        self.assertFalse(self.messages)
        self.mode = "auto"
        self.pool._failures["local"] = (2, 0)
        await self.ask()
        self.assertNotIn("local", self.pool._failures)

    async def test_401_uses_existing_refresh_and_429_does_not_retry(self):
        self.provider._source_id = "same"
        self.handshakes = [401, 101]
        await self.ask()
        self.refresh.assert_awaited_once()
        self.assertEqual(len(self.upgrades), 2)
        self.assertNotEqual(
            self.upgrades[0]["authorization"], self.upgrades[1]["authorization"]
        )
        self.replies = ["limit"]
        with self.assertRaises(ws.SocketStatusError) as caught:
            await self.ask()
        self.assertEqual(oauth.classify_codex_error(caught.exception), "rate_limit")
        self.assertEqual(len(self.messages), 2)
        self.assertFalse(self.requests)

    async def test_repeated_protocol_refusal_triggers_scoped_cooldown(self):
        self.replies = ["refused", "refused"]
        for _ in range(3):
            await self.ask()
        self.assertEqual(self.requested(), ["local"] * 3)
        self.assertEqual(len(self.upgrades), 2)
        self.provider._source_id = "other"
        await self.ask()
        self.assertEqual(len(self.upgrades), 3)
        self.assertEqual(self.upgrades[-1]["chatgpt-account-id"], "b")

    async def test_oversize_before_send_and_explicit_server_refusal(self):
        with patch.object(ws, "_MAX_MESSAGE", 8):
            await self.ask()
            self.assertFalse(self.upgrades)
            self.mode = "websocket"
            with self.assertRaises(ws.SocketUnavailable):
                await self.ask()
        self.mode = "auto"
        self.replies = ["large"]
        await self.ask()
        self.assertEqual(self.requested(), ["local"] * 2)
        self.assertEqual(len(self.messages), 1)

    async def test_advertised_message_limit_and_unsupported_proxy(self):
        self.handshake_headers[ws._SIZE_HEADER] = "32"
        await self.ask()
        self.assertEqual(len(self.upgrades), 1)
        self.assertFalse(self.messages)
        self.conf["provider_sources"][0]["proxy"] = "socks5://localhost:1"
        await self.ask()
        self.assertEqual(len(self.upgrades), 1)
        self.assertEqual(self.requested(), ["local", "local"])

    async def test_payload_refusals_skip_only_equally_large_or_larger_messages(self):
        for index, refusal in enumerate(
            (
                "large",
                [{"type": "error", "status": 413}],
                [{"type": "error", "error": {"code": "payload_too_large"}}],
            )
        ):
            with self.subTest(refusal=refusal):
                self.login["access_token"] += "-rotated"
                self.replies = [refusal, "ok"]
                large = [{**USER, "content": "字" * 4096}]
                before = len(self.messages)
                upgrades = len(self.upgrades)
                await self.ask(large)
                await self.ask(large, session="another")
                await self.ask([{**USER, "content": "x" * 13000}])
                result = await self.ask()
                self.assertEqual(result[-1].completion_text, "ok")
                self.assertEqual(len(self.messages) - before, 2)
                self.assertEqual(len(self.upgrades) - upgrades, 2)
                self.assertEqual(self.messages[-1]["input"], [USER])
                self.assertEqual(self.requested(), ["local"] * (3 * (index + 1)))
                self.assertEqual(
                    json.loads(self.requests[-2][1].content)["input"], large
                )
                self.assertFalse(self.pool._failures)

    async def test_advertised_size_skips_handshakes_and_preserves_idle_connection(self):
        self.handshake_headers[ws._SIZE_HEADER] = "1024"
        large = [{**USER, "content": "x" * 4096}]
        await self.ask()
        await self.ask(large)
        await self.ask(large, session="another")
        await self.ask(HISTORY)
        self.assertEqual(len(self.upgrades), 1)
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[-1]["previous_response_id"], "r1")
        self.assertEqual(self.requested(), ["local", "local"])
        self.mode = "websocket"
        with self.assertRaises(ws.SocketUnavailable):
            await self.ask(large, session="another")
        self.assertEqual(len(self.upgrades), 1)
        self.assertEqual(len(self.requests), 2)

    async def test_size_memory_expires_and_does_not_follow_another_source_or_login(
        self,
    ):
        large = [{**USER, "content": "x" * 4096}]
        self.replies = ["large"]
        await self.ask(large)
        await self.ask(large)
        self.assertEqual(len(self.upgrades), 1)
        self.provider._source_id = "other"
        await self.ask(large)
        self.assertEqual(self.upgrades[-1]["chatgpt-account-id"], "b")
        self.provider._source_id = "local"
        self.login["access_token"] += "-rotated"
        self.replies = ["large"]
        with patch.object(ws, "_SIZE_TTL", 0):
            await self.ask(large)
        await self.ask(large)
        self.assertEqual(len(self.upgrades), 4)
        self.assertEqual(len(self.messages), 4)
        self.assertEqual(self.requested(), ["local"] * 3)

    async def test_size_check_uses_incremental_wire_bytes(self):
        large = [{**USER, "content": "x" * 4096}]
        await self.ask(large)
        self.replies = ["large", "ok"]
        await self.ask(large, session="another")
        await self.ask([*large, ASSISTANT, NEXT])
        self.assertEqual(self.requested(), ["local"])
        self.assertEqual(self.messages[-1]["input"], [NEXT])
        self.assertEqual(self.messages[-1]["previous_response_id"], "r1")

    async def test_inflight_size_rejection_cannot_limit_a_new_login(self):
        self.mode = "websocket"
        large = [{**USER, "content": "x" * 4096}]
        self.replies = ["hold_large", "ok", "ok"]
        old = asyncio.create_task(self.ask(large))
        try:
            async with asyncio.timeout(3):
                await self.opened.wait()
                self.login["access_token"] += "-rotated"
                await self.ask()
        finally:
            self.release.set()
            with self.assertRaises(ws.UnsupportedSocketRequest):
                await old
        self.mode = "auto"
        await self.ask(large)
        self.assertFalse(self.requests or self.pool._failures or self.pool._size_limits)
        self.assertEqual(len(self.upgrades), 2)
        self.assertEqual(len(self.messages), 3)

    async def test_size_and_upgrade_refusals_after_creation_never_authorize_replay(
        self,
    ):
        await self.registry.edit("local", routing_mode="auto")
        for error in (
            {"type": "error", "status": 413},
            {"type": "error", "error": {"code": "payload_too_large"}},
            {"type": "error", "status": 426},
        ):
            with self.subTest(error=error):
                self.pool._failures.clear()
                before = len(self.messages)
                self.replies = [
                    [{"type": "response.created", "response": {"id": "new"}}, error]
                ]
                self.assert_interrupted_stream(await self.public())
                self.assertEqual(len(self.messages), before + 1)
                self.assertFalse(self.requests or self.pool._size_limits)

    async def test_no_replay_on_ambiguous_delivery_or_invalid_history(self):
        for case in (
            "closed",
            "malformed",
            "no_created",
            "wrong",
            "conflicting_id",
            "after_created",
            "stale",
            "partial",
        ):
            with self.subTest(case=case):
                self.pool._failures.clear()
                self.replies = [case]
                count = len(self.messages)
                items = await self.public()
                if case == "partial":
                    self.assertEqual([r.role for r in items], ["assistant", "err"])
                else:
                    self.assert_interrupted_stream(items)
                self.assertEqual(len(self.messages), count + 1)
                self.assertFalse(self.pool._idle)
                self.assertFalse(self.requests)

    async def test_observer_keeps_fragment_identity_and_prevents_replay(self):
        tool = FunctionTool(name="card", description="card", parameters={})
        seen = []
        tools = self.provider.with_tool_argument_observer(
            ToolSet(tools=[tool]), tool, lambda token, part: seen.append((token, part))
        )
        self.replies = ["tool", "preview_cut"]
        result = await self.public(func_tool=tools)
        self.assertEqual(result[-1].tools_call_args, [{"n": 1}])
        self.assertEqual(result[-1].tools_call_ids, ["call"])
        self.assertEqual(result[-1].usage.input_cached, 20)
        items = await self.public(func_tool=tools)
        self.assertEqual(items[-1].role, "err")
        self.assertEqual([s for _, s in seen], ['{"n":', "1}"] * 2)
        self.assertIs(seen[0][0], seen[1][0])
        self.assertIsNot(seen[0][0], seen[2][0])
        self.assertEqual(len(self.messages), 2)
        self.assertFalse(self.requests)

    async def test_cancel_and_early_consumer_close_discard_socket(self):
        self.replies = ["wait", "hold_chunk"]
        task = asyncio.create_task(self.ask())
        async with asyncio.timeout(3):
            await self.opened.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.pool._active or self.pool._idle)
        async with aclosing(
            self.provider.text_chat_stream(prompt="test", session_id="s")
        ) as stream:
            self.assertEqual((await anext(stream)).completion_text, "ok")
        self.assertFalse(self.pool._active or self.pool._idle)
        self.assertEqual(len(self.messages), 2)

    async def test_peer_close_aging_idle_cap_and_termination(self):
        await self.ask()
        await self.sockets[-1].close()
        async with asyncio.timeout(3):
            while self.pool._idle:
                await asyncio.sleep(0.01)
        with patch.object(ws, "_MAX_IDLE", 2):
            for i in range(3):
                await self.ask(session=str(i))
            self.assertEqual(len(self.pool._idle), 2)
            with patch.object(ws, "_IDLE_SECONDS", 0.03):
                await self.ask()
                await asyncio.sleep(0.1)
        self.assertEqual(len(self.pool._idle), 1)
        await self.pool.close()
        self.assertFalse(self.pool._idle or self.pool._active or self.pool._closing)
        self.assertTrue(self.pool._client.closed)

    async def test_idle_timeout_and_reasoning_event(self):
        self.replies = ["reasoning", "wait"]
        result = await self.public()
        self.assertTrue(any(r.reasoning_content == "thought" for r in result))
        self.provider.timeout = 0.1
        self.assertEqual((await self.public())[-1].role, "err")
        self.assertFalse(self.pool._active or self.pool._idle)
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(len(self.upgrades), 1)

    def test_identity_requires_known_sender_when_an_event_exists(self):
        event = SimpleNamespace(unified_msg_origin="room", get_sender_id=lambda: "one")
        context = provider_module.bot_citations.event_context
        token = context.set(event)
        try:
            first = provider_module._session_scope("room", None)
            event.get_sender_id = lambda: "two"
            self.assertNotEqual(first, provider_module._session_scope("room", None))
            event.get_sender_id = lambda: ""
            self.assertIsNone(provider_module._session_scope("room", None))
        finally:
            context.reset(token)

    def test_explicit_routes_ignore_environment(self):
        with patch.object(ws, "getproxies", side_effect=AssertionError):
            self.assertEqual(ws.resolve_proxy(ws.DIRECT_PROXY), "")
            self.assertEqual(
                ws.resolve_proxy("http://custom:7890"), "http://custom:7890"
            )

    def test_resolve_proxy_matches_httpx_rules(self):
        self.assertEqual(ws.resolve_proxy("127.0.0.1:7890"), "http://127.0.0.1:7890")
        codex_ws = "wss://chatgpt.com/backend-api/codex/responses"
        proxy = "127.0.0.1:7890"
        for no_proxy, expected in (
            ("https://chatgpt.com", ""),
            ("localhost,*", ""),
            (".chatgpt.com", "http://127.0.0.1:7890"),
        ):
            with (
                self.subTest(no_proxy=no_proxy),
                patch.object(ws, "_URL", codex_ws),
                patch.object(ws, "proxy_bypass", ws._STDLIB_PROXY_BYPASS),
                patch.object(
                    ws, "getproxies", return_value={"https": proxy, "no": no_proxy}
                ),
            ):
                self.assertEqual(ws.resolve_proxy(""), expected)

    async def test_proxy_407_strict_503_null_response_id_and_cooldown_reset(self):
        # ClientHttpProxyError(407) raises SocketStatusError(407) instead of SocketUnavailable.
        req_info = SimpleNamespace(real_url="https://chatgpt.com")
        proxy_407 = ws.aiohttp.ClientHttpProxyError(
            req_info, (), status=407, message="Proxy Auth Required"
        )
        pool = ws.SocketPool()
        self.addAsyncCleanup(pool.close)
        route = ws.SocketRoute.create(
            source="s",
            owner=b"o",
            session=b"sess",
            model="test",
            token="tok",
            headers={},
            proxy="http://127.0.0.1:8080",
            timeout=None,
            auto=True,
            incremental=False,
        )
        pool.bind("s", b"o")
        pool._client = SimpleNamespace(
            ws_connect=AsyncMock(side_effect=proxy_407), close=AsyncMock()
        )
        with self.assertRaises(ws.SocketStatusError) as caught:
            await pool._connect(route)
        self.assertEqual(caught.exception.status_code, 407)

        # Explicit websocket mode turns 503 handshake into retryable SocketStatusError(503).
        ws_503 = ws.aiohttp.WSServerHandshakeError(
            req_info, (), status=503, message="Unavailable"
        )
        strict_route = ws.SocketRoute.create(
            source="s",
            owner=b"o",
            session=b"sess",
            model="test",
            token="tok",
            headers={},
            proxy="",
            timeout=None,
            auto=False,
            incremental=False,
        )
        pool._client.ws_connect = AsyncMock(side_effect=ws_503)
        with self.assertRaises(ws.SocketStatusError) as caught:
            await pool._connect(strict_route)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(oauth.classify_codex_error(caught.exception), "temporary")

        # Expired cooldown resets failure counter so 1 failure doesn't immediately re-cooldown.
        pool._failures["s"] = (2, 0.001)
        pool._failed(route)
        self.assertEqual(pool._failures["s"][0], 1)
        self.assertEqual(pool._failures["s"][1], 0)

        # Explicit "response_id": null on error must not be treated as unbound mismatch.
        self.replies = [
            [
                {
                    "type": "error",
                    "response_id": None,
                    "status": 503,
                    "error": {"code": "server_error", "message": "retryable"},
                }
            ],
            "ok",
        ]
        self.mode = "websocket"
        result = await self.ask()
        self.assertEqual(result[-1].completion_text, "ok")

    async def test_account_disable_and_unload_invalidate_idle_websockets(self):
        self.mode = "websocket"
        await self.ask()
        self.assertEqual(len(self.pool._idle), 1)
        await self.coordinator.providers.edit("local", enabled=False)
        self.assertEqual(len(self.pool._idle), 0)
        await self.coordinator.providers.edit("local", enabled=True)
        await self.ask()
        self.assertEqual(len(self.pool._idle), 1)
        await self.coordinator.close_transports()
        self.assertEqual(len(self.pool._idle), 0)
        self.assertTrue(self.pool._closed)


if __name__ == "__main__":
    unittest.main()
