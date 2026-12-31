"""Exercise source routing through the real SDK with isolated, fake transports."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import unittest
from base64 import b64decode, b64encode
from collections import OrderedDict
from contextlib import asynccontextmanager
from copy import copy, deepcopy
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zlib import compress, crc32

sys.path.insert(0, str(Path(__file__).parent))
import httpx
from astrbot.core import db_helper
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.db.po import PlatformMessageHistory
from astrbot.core.message.components import Reply
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.register import llm_tools
from local_codex_test import Config, jwt, local, store
from login_test import payload, plugin, request_context
from openai import BadRequestError, PermissionDeniedError
from PIL import Image

if find_spec("astrbot.core.astr_agent_runtime") is not None:
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
else:
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

oauth = importlib.import_module(f"{plugin.__package__}.src.oauth")
provider_module = importlib.import_module(f"{plugin.__package__}.src.provider")
provider_routing = importlib.import_module(f"{plugin.__package__}.src.provider_routing")
runtime = importlib.import_module(f"{plugin.__package__}.src.runtime")
usage_service = importlib.import_module(f"{plugin.__package__}.src.usage")
codex_request = importlib.import_module(f"{plugin.__package__}.src.codex_request")
image_generation = importlib.import_module(f"{plugin.__package__}.src.image_generation")
web_api = importlib.import_module(f"{plugin.__package__}.src.web_api")

FETCH_RATE_LIMITS = oauth.fetch_rate_limits
USAGE_BODY = {"rate_limit": {"primary_window": {"used_percent": 25}}}
STARTUP_WINDOW = 0.5


def completed(output, *deltas) -> httpx.Response:
    event = {
        "type": "response.completed",
        "response": {
            "id": "resp",
            "status": "completed",
            "output": output,
        },
    }
    return httpx.Response(
        200,
        text="".join(f"data: {json.dumps(item)}\n\n" for item in (*deltas, event)),
        headers={"content-type": "text/event-stream"},
    )


def image_response(png: bytes) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"b64_json": b64encode(png).decode()}]})


def sample_png(color: str = "blue") -> bytes:
    output = BytesIO()
    with Image.new("RGB", (3, 2), color) as image:
        image.save(output, format="PNG")
    return output.getvalue()


FORBIDDEN_BODIES = (
    {"text": "<html><body>Forbidden</body></html>"},
    {"json": {"error": {"code": "unsupported_country_region_territory"}}},
    {"json": ["unsupported_country_region_territory"]},
    {"json": "Forbidden"},
    {"content": "null"},
    {"json": {"error": ["Forbidden"]}},
)
AUTH_FAILURES = (
    (401, {"text": "<html>Unauthorized</html>"}),
    (401, {"json": ["Unauthorized"]}),
    (403, {"json": {"error": {"code": "invalid_token"}}}),
    (403, {"json": {"error": {"code": "invalid_grant"}}}),
    (400, {"json": {"code": "invalid_token"}}),
    (400, {"json": {"error": "invalid_grant"}}),
)


class RoutingFixture(unittest.IsolatedAsyncioTestCase):
    def assert_interrupted_stream(self, items):
        self.assertEqual(
            [(r.role, r.is_chunk) for r in items],
            [("err", True), ("err", False)],
        )
        self.assertTrue(items[-1]._codex_delivery_unknown)
        self.assertTrue(items[0].completion_text)
        self.assertEqual(items[0].completion_text, items[-1].completion_text)
        self.assertFalse(any(item.tools_call_ids for item in items))

    async def asyncSetUp(self):
        def source(sid, account, **extra):
            return {
                "id": sid,
                "type": "OpenAI Subscribe",
                "enable": True,
                "credential_mode": "device_oauth",
                "name": sid,
                "oauth_routing_mode": "fixed",
                "proxy": "http://" + sid + ":8080",
                "originator": sid,
                "user_agent": "agent-" + sid,
                "custom_headers": {"X-Source": sid, "Authorization": "stale"},
                "key": json.dumps(
                    {
                        "access_token": jwt(account),
                        "account_id": account,
                        "refresh_token": "refresh-" + sid,
                        "expires": 9999999999,
                    }
                ),
                **extra,
            }

        self.conf = Config(
            provider_sources=[
                source(
                    "local",
                    "a",
                    credential_mode="local_codex",
                    oauth_routing_mode="auto",
                ),
                source("same", "a"),
                source("other", "b"),
            ],
            provider=[{"id": "model", "provider_source_id": "local", "enable": True}],
        )
        self.login = {
            "access_token": jwt("a"),
            "account_id": "a",
            "refresh_token": "local-refresh",
            "expires": 9999999999,
        }
        self.refresh = AsyncMock(
            side_effect=lambda creds, proxy: {
                **creds,
                "access_token": creds["access_token"] + "-new",
            }
        )
        self.coordinator = local.LocalCredentialCoordinator(
            SimpleNamespace(default_conf=self.conf),
            provider_type="OpenAI Subscribe",
            default_source_id="local",
            default_source_factory=dict,
            refresh_credentials=self.refresh,
            local_store=SimpleNamespace(
                read=lambda **_: SimpleNamespace(credentials=self.login)
            ),
        )
        self.registry = self.coordinator.providers
        patcher = patch.object(
            runtime, "get_coordinator", return_value=self.coordinator
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = plugin.ProviderOpenAICodex(
            {
                "id": "model",
                "provider_source_id": "local",
                "model": "test-model",
                "key": "",
                "proxy": "",
                "custom_headers": {"X-Source": "local"},
            },
            {},
        )
        self.addAsyncCleanup(self.provider.terminate)
        # Older AstrBot versions leave the SDK default retries enabled.
        # Routing must own every HTTP attempt regardless of the root client.
        self.provider.client.max_retries = 2
        self.outcomes = {}
        self.requests = []
        self.transports = []
        self.on_request = None
        self.on_sleep = None
        self.output = []
        self.catalog_outcomes = []
        self.catalog_requests = []
        self.enterContext(
            patch.object(
                oauth,
                "_catalog_cache_dir",
                Path(self.enterContext(TemporaryDirectory())),
            )
        )
        oauth._catalog_service_tiers.clear()
        oauth._catalog_fetch_failed_until.clear()
        oauth._catalog_fetch_tasks.clear()
        self.addCleanup(oauth._catalog_service_tiers.clear)
        self.addCleanup(oauth._catalog_fetch_failed_until.clear)
        self.addCleanup(oauth._catalog_fetch_tasks.clear)

        async def handle(request):
            sid = request.headers["originator"]
            self.requests.append((sid, request))
            if self.on_request:
                await self.on_request(sid)
            queue = self.outcomes.get(sid, [])
            outcome = queue.pop(0) if queue else "ok"
            if isinstance(outcome, httpx.Response):
                return outcome
            if outcome == "network":
                raise httpx.ConnectError("connection failed", request=request)
            if outcome == "wait":
                await asyncio.Event().wait()
            if outcome == "cancel":
                raise asyncio.CancelledError()
            if isinstance(outcome, int):
                return httpx.Response(
                    outcome, json={"error": {"message": "test error"}}
                )
            if outcome == "quota":
                return httpx.Response(
                    429,
                    json={"error": {"code": "usage_limit_reached", "message": "quota"}},
                )
            if outcome == "partial":
                events = [
                    {"type": "response.output_text.delta", "delta": "partial"},
                    {"error": {"code": "server_error", "message": "failed"}},
                ]
            else:
                events = [
                    {"type": "response.output_text.delta", "delta": sid},
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "success",
                            "status": "completed",
                            "output": [],
                        },
                    },
                ]
            body = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
            if outcome == "slow":
                # Emulate a model that thinks before its first delta.
                class SlowBody(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        loop = asyncio.get_running_loop()
                        ready = loop.create_future()
                        loop.call_later(STARTUP_WINDOW * 2, ready.set_result, None)
                        await ready
                        yield body.encode()

                return httpx.Response(
                    200,
                    stream=SlowBody(),
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(
                200, text=body, headers={"content-type": "text/event-stream"}
            )

        def transport(config):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            self.transports.append((config["proxy"], client))
            return client

        self.provider._create_http_client = transport

        def catalog_handle(request):
            self.catalog_requests.append(request)
            if self.catalog_outcomes:
                return self.catalog_outcomes.pop(0)
            return httpx.Response(200, json={"models": [{"slug": "live-model"}]})

        def catalog_client(name, proxy):
            client = httpx.AsyncClient(transport=httpx.MockTransport(catalog_handle))
            self.transports.append((proxy, client))
            return client

        patcher = patch.object(oauth, "create_proxy_client", new=catalog_client)
        patcher.start()
        self.addCleanup(patcher.stop)

        async def sleep(_):
            if self.on_sleep:
                await self.on_sleep()

        patcher = patch.object(provider_module.asyncio, "sleep", new=sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(
            oauth,
            "fetch_rate_limits",
            new=AsyncMock(
                return_value={
                    "windows": [{"used_percent": 100, "reset_at": 9999999999}]
                }
            ),
        )
        self.usage = patcher.start()
        self.addCleanup(patcher.stop)

    async def collect(self, *, limit=5, public=False):
        if public:
            self.provider._prepare_chat_payload = AsyncMock(
                return_value=({"model": "test-model", "input": []}, None)
            )
            stream = self.provider.text_chat_stream(
                prompt="test", request_max_retries=limit
            )
        else:
            stream = self.provider._stream_with_current_credentials(
                {"model": "test-model", "input": []},
                None,
                request_max_retries=limit,
            )
        try:
            async for item in stream:
                self.output.append(item)
        finally:
            await stream.aclose()

    def requested(self):
        return [sid for sid, _ in self.requests]

    def transports_released(self):
        """Only the pooled per-source transports may stay open between requests."""
        pooled = {id(client) for client in self.provider._transport_pool.clients}
        return all(
            client.is_closed or id(client) in pooled for _, client in self.transports
        )


class RoutingTests(RoutingFixture):
    async def test_legacy_and_invalid_settings_keep_http_sse_without_opt_in(self):
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(schema["upstream_transport"]["default"], "http_sse")
        self.assertIs(schema["websocket_incremental"]["default"], False)
        for settings in (
            {},
            {"upstream_transport": "http_sse", "websocket_incremental": True},
            {"upstream_transport": "unknown", "websocket_incremental": True},
        ):
            context = SimpleNamespace(
                get_registered_star=Mock(return_value=SimpleNamespace(config=settings))
            )
            with (
                self.subTest(settings=settings),
                patch.object(runtime, "_context", context),
                patch.object(
                    self.provider._socket_pool,
                    "stream",
                    side_effect=AssertionError("unexpected WebSocket"),
                ),
            ):
                self.assertEqual(runtime.transport_settings(), ("http_sse", False))
                await self.collect()
        self.assertEqual(self.requested(), ["local"] * 3)

    async def test_instruction_position_follows_the_wire_model(self):
        for model, override, prepend in (
            ("gpt-6.2", None, True),
            ("gpt-6.3-astra", None, True),
            ("openai/GPT-6.10-sol", None, True),
            ("gpt-6.1-terra", "gpt-7", True),
            ("gpt-6.3-astra", "gpt-6.1-terra", False),
            ("gpt-6-sol", None, False),
            ("gpt-5.6", None, False),
            ("gpt-6.2preview", None, False),
            ("unknown", None, False),
        ):
            with self.subTest(model=model, override=override):
                self.provider.provider_config["custom_extra_body"] = (
                    {"model": override} if override else {}
                )
                await self.provider.text_chat(
                    prompt="Hello", system_prompt="  Keep whitespace.\n", model=model
                )
                body = json.loads(self.requests[-1][1].content)
                self.assertEqual(body["model"], override or model)
                if prepend:
                    self.assertNotIn("instructions", body)
                    self.assertEqual(
                        body["input"].pop(0),
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {"type": "input_text", "text": "  Keep whitespace.\n"}
                            ],
                        },
                    )
                else:
                    self.assertEqual(body["instructions"], "  Keep whitespace.\n")
                self.assertEqual([m["role"] for m in body["input"]], ["user"])

    async def test_cached_instructions_include_search_guidance_once(self):
        extra = {"instructions": "Override", "reasoning_effort": "high"}
        self.provider.provider_config["custom_extra_body"] = extra
        with (
            patch.object(runtime, "native_web_search_enabled", return_value=True),
            patch.object(
                provider_module.scoped_search,
                "routing_instructions",
                return_value="Search",
            ),
        ):
            await self.provider.text_chat(
                prompt="Hello", system_prompt="Original", model="gpt-6.2-sol"
            )
        body = json.loads(self.requests[-1][1].content)
        self.assertNotIn("instructions", body)
        self.assertEqual(body["input"][0]["content"][0]["text"], "Override\n\nSearch")
        self.assertEqual(body["tools"][0]["type"], "web_search")
        self.assertEqual(body["reasoning"]["effort"], "high")
        self.assertEqual(
            extra, {"instructions": "Override", "reasoning_effort": "high"}
        )

    async def test_hosted_sources_belong_to_one_completed_authorized_tool(self):
        tool = FunctionTool(name="read_card", description="Read", parameters={})
        receipt = Mock()
        tools = self.provider.with_tool_argument_observer(
            ToolSet(tools=[tool]), tool, lambda *_: None, on_sources=receipt
        )
        search = {
            "type": "web_search_call",
            "id": "web",
            "status": "completed",
            "action": {
                "type": "search",
                "query": "private query",
                "sources": [
                    {"type": "url", "url": "https://example.org/doc"},
                    {"type": "url", "url": "https://example.org/doc"},
                    {"type": "url", "url": "https://user:token@example.org/"},
                    {"type": "url", "url": "https://example.org/a\nb"},
                    {"type": "url", "url": "file:///not-a-page"},
                ],
            },
        }
        call = {
            "type": "function_call",
            "name": tool.name,
            "id": "item",
            "call_id": "call",
            "arguments": "{}",
        }
        citation = "https://example.org/doc?utm_source=abc"
        message = {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Document",
                    "annotations": [
                        {"type": "url_citation", "url": citation, "title": "Doc"}
                    ],
                }
            ],
        }
        self.outcomes["local"] = [
            completed([search, message, call]),
            completed([search, call, {**call, "id": "other", "call_id": "second"}]),
            completed([search, call]),
        ]
        with patch.object(runtime, "native_web_search_enabled", return_value=True):
            for i in range(3):
                if i == 2:
                    tools.tools = [
                        FunctionTool(name=tool.name, description="Other", parameters={})
                    ]
                reply = await self.provider.text_chat(prompt="Read", func_tool=tools)
                self.assertTrue(reply.tools_call_name)
                sent = json.loads(self.requests[-1][1].content)
                self.assertEqual(
                    "web_search_call.action.sources" in sent.get("include", []), i != 2
                )
        receipt.assert_called_once_with("call", (citation, "https://example.org/doc"))

    async def test_streamed_sources_can_move_to_a_matching_view_without_leaking_handles(
        self,
    ):
        tool = FunctionTool(name="reader", description="Read", parameters={})
        receive = Mock(side_effect=[True, None, RuntimeError("view unavailable")])
        tools = self.provider.with_tool_argument_observer(
            ToolSet(tools=[tool]), tool, lambda *_: None, on_sources=receive
        )
        pieces = [
            "First",
            "\ue200ci",
            "te\ue202turn12search0",
            "\ue202turn12view1\ue201 and",
            " last.",
        ]
        url = "https://example.org/first"
        message = {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "".join(pieces),
                    "annotations": [
                        {"type": "url_citation", "url": url, "title": "Article"}
                    ],
                }
            ],
        }
        call = {
            "type": "function_call",
            "name": tool.name,
            "call_id": "one",
            "id": "item",
            "arguments": "{}",
        }
        self.outcomes["local"] = [
            completed(
                output,
                *({"type": "response.output_text.delta", "delta": s} for s in pieces),
            )
            for output in ([message, call], [message, call], [message, call], [message])
        ]
        with patch.object(runtime, "native_web_search_enabled", return_value=True):
            for index in range(4):
                replies = [
                    r
                    async for r in self.provider.text_chat_stream(
                        prompt="Read", func_tool=tools
                    )
                ]
                chunks = [r.completion_text for r in replies if r.is_chunk]
                self.assertEqual(chunks[0], "First")
                self.assertEqual("".join(chunks[:3]), "First and last.")
                # The terminal response retains public sources for tool execution and history.
                self.assertIn(url, replies[-1].completion_text)
                self.assertNotIn("turn12", replies[-1].completion_text)
                self.assertEqual(url in "".join(chunks), index != 0)
        self.assertEqual(receive.call_count, 3)

    async def test_transport_is_reused_per_source_until_account_changes(self):
        self.provider._source_id = "same"
        await self.collect()
        await self.collect()
        inference = [c for proxy, c in self.transports if proxy == "http://same:8080"]
        self.assertEqual(len(inference), 1)
        self.assertFalse(inference[0].is_closed)

        self.conf["provider_sources"][1]["key"] = json.dumps(
            {
                "access_token": jwt("c"),
                "account_id": "c",
                "refresh_token": "refresh-c",
                "expires": 9999999999,
            }
        )
        await self.collect()
        inference = [c for proxy, c in self.transports if proxy == "http://same:8080"]
        self.assertEqual(len(inference), 2)
        self.assertTrue(inference[0].is_closed)
        self.assertFalse(inference[1].is_closed)
        self.assertTrue(self.transports_released())

        await self.provider.terminate()
        self.assertTrue(all(client.is_closed for _, client in self.transports))

    async def test_single_source_switch_updates_existing_instance_and_headers(self):
        self.coordinator.default_source_factory = lambda: {
            "id": "local",
            "type": "OpenAI Subscribe",
            "key": "",
        }
        await self.registry.migrate()
        self.assertEqual(len(self.conf["provider_sources"]), 1)
        await self.registry.update_routing("other")
        await self.registry.update_routing(None, model_id="model")
        await self.collect()
        self.assertEqual(self.requested(), ["other"])
        request = self.requests[-1][1]
        self.assertEqual(request.headers["chatgpt-account-id"], "b")
        self.assertEqual(request.headers["authorization"], "Bearer " + jwt("b"))
        self.assertEqual(request.headers["x-source"], "other")
        self.assertEqual(self.transports[-1][0], "http://other:8080")
        await self.registry.update_routing("local", model_id="model")
        self.outcomes["local"] = ["network", "network"]
        await self.collect()
        self.assertEqual(self.requested(), ["other", "local", "local", "other"])

    async def test_quota_fallback_deduplicates_and_uses_full_source_connection(self):
        self.outcomes["local"] = [
            httpx.Response(
                429,
                json={
                    "error": {"code": "usage_limit_reached", "resets_at": 9999999999}
                },
            )
        ]
        before = deepcopy(self.conf["provider"])
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])
        self.usage.assert_not_awaited()
        self.assertEqual(
            self.coordinator.read_snapshot("local").cooldown_until, 9999999999
        )
        request = self.requests[-1][1]
        self.assertEqual(request.headers["chatgpt-account-id"], "b")
        self.assertEqual(request.headers["authorization"], "Bearer " + jwt("b"))
        self.assertEqual(request.headers["user-agent"], "agent-other")
        self.assertEqual(request.headers["x-source"], "other")
        self.assertEqual(json.loads(request.content)["model"], "test-model")
        self.assertEqual(self.transports[-1][0], "http://other:8080")
        self.assertTrue(self.transports_released())
        self.assertEqual(self.conf["provider"], before)
        self.assertEqual(self.provider._source_id, "local")
        self.assertEqual(self.coordinator.account_view("same")["status"], "cooling")
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other", "other"])

    def tool_quota_stream(self, *, observer=None, hosted=False):
        tool = FunctionTool(name="lookup_order", description="Lookup", parameters={})
        tools = ToolSet(tools=[tool])
        if observer is not None:
            tools = self.provider.with_tool_argument_observer(tools, tool, observer)
        events = [
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "name": tool.name,
                    "id": "item",
                    "call_id": "call",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "item",
                "delta": '{"code":',
            },
        ]
        if hosted:
            events = [{"type": "response.web_search_call.searching", "item_id": "item"}]
        events.append({"type": "error", "error": {"code": "usage_limit_reached"}})
        self.outcomes["local"] = [
            httpx.Response(
                200,
                text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
                headers={"content-type": "text/event-stream"},
            )
        ]
        return self.provider.text_chat_stream(
            prompt="look up an order",
            session_id="room",
            func_tool=tools,
            request_max_retries=4,
        )

    async def tool_quota(self, **kwargs):
        return [item async for item in self.tool_quota_stream(**kwargs)]

    async def test_private_tool_arguments_allow_quota_failover(self):
        result = await self.tool_quota()
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(result[-1].completion_text, "other")
        self.assertFalse(result[-1].tools_call_ids)
        self.usage.assert_awaited_once()
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other", "other"])

    async def test_observed_arguments_cool_account_without_replay_even_on_callback_error(
        self,
    ):
        observer = Mock(side_effect=ValueError("consumer failed after delivery"))
        result = await self.tool_quota(observer=observer)
        observer.assert_called_once()
        self.assert_interrupted_stream(result)
        self.assertEqual(self.requested(), ["local"])
        self.usage.assert_awaited_once()
        self.assertEqual(self.coordinator.account_view("same")["status"], "cooling")
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])

    async def test_hosted_tool_cools_account_without_replay(self):
        result = await self.tool_quota(hosted=True)
        self.assert_interrupted_stream(result)
        self.assertEqual(self.requested(), ["local"])
        self.usage.assert_awaited_once()
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")

    async def test_hosted_snapshot_prevents_retry_and_account_failover(self):
        for code in ("server_error", "rate_limit_exceeded", "usage_limit_reached"):
            with self.subTest(code=code):
                self.requests.clear()
                self.output.clear()
                failure = {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "output": [{"type": "web_search_call", "status": "completed"}],
                        "error": {"code": code},
                    },
                }
                self.outcomes["local"] = [
                    httpx.Response(
                        200,
                        text=f"data: {json.dumps(failure)}\n\n",
                        headers={"content-type": "text/event-stream"},
                    )
                ]
                await self.collect(public=True)
                self.assertEqual(self.requested(), ["local"])
                self.assert_interrupted_stream(self.output)
                self.assertEqual(
                    self.usage.await_count, int(code == "usage_limit_reached")
                )
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])

    async def test_sdk_close_error_cannot_hide_hosted_snapshot_quota(self):
        class Failure(httpx.AsyncByteStream):
            async def __aiter__(self):
                event = {
                    "type": "error",
                    "error": {"code": "usage_limit_reached"},
                    "response": {"output": [{"type": "web_search_call"}]},
                }
                yield f"data: {json.dumps(event)}\n\n".encode()

            async def aclose(self):
                raise httpx.CloseError("fixture")

        self.outcomes["local"] = [
            httpx.Response(
                200, stream=Failure(), headers={"content-type": "text/event-stream"}
            )
        ]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local"])
        self.assert_interrupted_stream(self.output)
        self.usage.assert_awaited_once()
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")

    async def test_cooldown_write_failure_cannot_replay_a_preview(self):
        with patch.object(
            self.coordinator, "mark_cooling", side_effect=OSError("write failed")
        ) as mark:
            result = await self.tool_quota(observer=Mock(return_value=None))
        mark.assert_awaited_once()
        self.assert_interrupted_stream(result)
        self.assertEqual(self.requested(), ["local"])

    async def test_disabled_preferred_does_not_disable_same_account(self):
        await self.registry.edit("local", enabled=False)
        await self.collect()
        self.assertEqual(self.requested(), ["same"])

    async def image_entrypoints(self, config=None):
        star = object.__new__(plugin.OpenAI_OAuth_Plugin)
        star.config = {"image_enabled": True}
        star._image_accounts = OrderedDict()
        star.context = SimpleNamespace(
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="conversation")
            ),
            get_provider_by_id=lambda provider_id: (
                self.provider if provider_id == "model" else None
            ),
            get_config=lambda *, umo: config or {},
        )
        extras = {}
        event = SimpleNamespace(
            unified_msg_origin="session",
            set_extra=extras.__setitem__,
            get_extra=extras.get,
            send=AsyncMock(),
            should_call_llm=lambda _: None,
        )
        await star.prepare_image_tool(
            event,
            SimpleNamespace(
                conversation=SimpleNamespace(cid="conversation"), func_tool=None
            ),
        )
        await star.remember_image_account(event, self.output[-1])
        return star, event

    async def test_empty_continuation_after_image_delivery(self):
        await self.collect()
        star, event = await self.image_entrypoints()
        star.context.get_registered_star = lambda _: star
        event.get_messages = lambda: [plugin.Image.fromBytes(sample_png("red"))]
        self.addCleanup(runtime.astrbot_image_bridge.install(runtime.PROVIDER_TYPE))
        runner = ToolLoopAgentRunner()
        for tool_name, image_only, delivered in (
            (image_generation.TOOL_NAME, True, True),
            (image_generation.TOOL_NAME, True, False),
            (image_generation.TOOL_NAME, False, True),
            (image_generation.EDIT_TOOL_NAME, True, True),
        ):
            with self.subTest(
                tool=tool_name, image_only=image_only, delivered=delivered
            ):
                tool = copy(llm_tools.get_func(tool_name))
                tool.handler = getattr(star, tool_name)
                self.requests.clear()
                event.send.reset_mock()
                event.send.side_effect = (
                    None if delivered else OSError("Delivery failed")
                )
                call = {
                    "type": "function_call",
                    "name": tool.name,
                    "call_id": "draw",
                    "arguments": json.dumps(
                        {"prompt": "Harbor", "image_only": image_only}
                    ),
                }
                self.outcomes["local"] = [
                    completed([call]),
                    image_response(sample_png()),
                    completed([])
                    if image_only
                    else completed(
                        [],
                        {
                            "type": "response.reasoning_summary_text.delta",
                            "delta": "Planning the reply.",
                        },
                    ),
                ]
                context = ContextWrapper(
                    context=SimpleNamespace(event=event, context=star.context)
                )
                await runner.reset(
                    self.provider,
                    ProviderRequest(
                        prompt="Make the harbor blue", func_tool=ToolSet(tools=[tool])
                    ),
                    context,
                    FunctionToolExecutor(),
                    BaseAgentRunHooks(),
                )
                for _ in range(2):
                    async for _ in runner.step():
                        pass
                event.send.assert_awaited_once()
                self.assertTrue(runner.done())
                endpoint = (
                    "edits"
                    if tool_name == image_generation.EDIT_TOOL_NAME
                    else "generations"
                )
                expected = ["responses", endpoint, "responses"]
                if not (image_only and delivered):
                    expected.append("responses")
                self.assertEqual(
                    [r.url.path.rsplit("/", 1)[-1] for _, r in self.requests], expected
                )
                self.assertEqual(
                    runner.final_llm_resp.completion_text,
                    plugin.messages.text("image.sent")
                    if image_only and delivered
                    else "local",
                )

    async def test_edits_use_each_current_attachment_and_the_serving_account(self):
        self.outcomes["local"] = [429]
        await self.collect()
        account = self.output[-1]._codex_image_account
        self.assertEqual(account.source_id, "other")
        star, first = await self.image_entrypoints()
        _, second = await self.image_entrypoints()
        second.unified_msg_origin = "another-session"
        star.config["image_account"] = "other"
        quoted = Reply(
            id="previous", chain=[plugin.Image.fromBytes(sample_png("green"))]
        )
        sources = {"Night scene": sample_png("red"), "Snow scene": sample_png("yellow")}
        output = sample_png()
        self.outcomes["other"] = [image_response(output), image_response(output)]

        async def edit(event, prompt):
            event.get_messages = lambda: [
                quoted,
                plugin.Image.fromBytes(sources[prompt]),
            ]
            token = image_generation.tool_invocation.set(
                image_generation.ToolInvocation(account, 120)
            )
            try:
                result = await star.codex_edit_image(event, prompt)
            finally:
                image_generation.tool_invocation.reset(token)
            self.assertEqual(result, plugin.messages.text("image.sent"))
            self.assertEqual(
                event.send.await_args.args[0].chain[0].file,
                plugin.Image.fromBytes(output).file,
            )

        await asyncio.gather(edit(first, "Night scene"), edit(second, "Snow scene"))
        self.assertEqual(self.requested(), ["local", "other", "other", "other"])
        chat_request = self.requests[1][1]
        for _, request in self.requests[2:]:
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), f"{oauth.CODEX_BASE}/images/edits")
            self.assertEqual(request.headers["content-type"], "application/json")
            for key in ("authorization", "chatgpt-account-id"):
                self.assertEqual(request.headers[key], chat_request.headers[key])
            body = json.loads(request.content)
            self.assertEqual(body["model"], "gpt-image-2")
            self.assertEqual(body["output_format"], "png")
            [image] = body["images"]
            header, encoded = image["image_url"].split(",")
            self.assertEqual(header, "data:image/png;base64")
            self.assertEqual(b64decode(encoded, validate=True), sources[body["prompt"]])

    async def test_chatui_followup_uses_latest_bot_image_before_the_turn(self):
        await self.collect()
        star, _ = await self.image_entrypoints()
        event = Mock(spec=WebChatMessageEvent)
        event.message_obj = SimpleNamespace(message_id="followup-run")
        event.unified_msg_origin = "webchat"
        event.get_messages.return_value = []
        await db_helper.initialize()
        await db_helper.create_platform_session("user", session_id="followup")
        directory = Path(self.enterContext(TemporaryDirectory()))
        red, blue = sample_png("red"), sample_png("blue")

        async def save_image(data, name):
            path = directory / name
            path.write_bytes(data)
            return (
                await db_helper.insert_attachment(str(path), "image", "image/png")
            ).attachment_id

        original = {
            "type": "view",
            "name": "image_progress",
            "attachment_id": await save_image(red, "original.png"),
        }
        other = {"type": "image", "attachment_id": await save_image(blue, "other.png")}
        turn_key = (
            "turn_id"
            if hasattr(PlatformMessageHistory, "turn_id")
            else "llm_checkpoint_id"
        )
        run = SimpleNamespace(
            username="user",
            session_id="followup",
            platform_history_id="webchat",
            status="running",
        )

        async def save(role, parts, session="followup", **turn):
            await db_helper.insert_platform_message_history(
                "webchat",
                session,
                {"type": role, "message": parts},
                sender_id=role,
                **turn,
            )

        async def start_turn(name):
            setattr(run, turn_key, name)
            await save("user", [], **{turn_key: name})

        token = image_generation.tool_invocation.set(
            image_generation.ToolInvocation(self.output[-1]._codex_image_account, 120)
        )
        self.addCleanup(image_generation.tool_invocation.reset, token)
        state = SimpleNamespace(service=SimpleNamespace(db=db_helper), run=run)
        self.enterContext(
            patch.dict(plugin.chatui_citations._active_runs, {"followup-run": state})
        )
        tools = ToolSet(
            tools=[
                llm_tools.get_func(name)
                for name in (
                    image_generation.EDIT_TOOL_NAME,
                    image_generation.TOOL_NAME,
                )
            ]
        )
        request = plugin.ProviderRequest(func_tool=tools)
        await star.prepare_image_tool(event, request)
        self.assertEqual(request.func_tool.tools, tools.tools)
        await save("bot", [other])
        await save("bot", [original])
        await save("bot", [other], session="another-chat")
        await save("bot", [{"type": "plain", "text": "Please attach the image."}])
        await start_turn("edit-to-daytime")
        # A later response must not change this turn's source.
        await save("bot", [other])
        self.outcomes["local"] = [image_response(blue), image_response(red)]
        for attachments, expected in (
            ([], red),
            ([plugin.Image.fromBytes(blue)], blue),
        ):
            event.get_messages.return_value = attachments
            self.assertEqual(
                await star.codex_edit_image(event, "Change the background"),
                plugin.messages.text("image.sent"),
            )
            sent = self.requests[-1][1]
            self.assertEqual(str(sent.url), f"{oauth.CODEX_BASE}/images/edits")
            ref = json.loads(sent.content)["images"][0]["image_url"]
            self.assertEqual(b64decode(ref.split(",")[1]), expected)

        await save("bot", [original, other])
        await start_turn("after-two-images")
        event.get_messages.return_value = []
        self.assertEqual(
            await star.codex_edit_image(event, "Change it again"),
            plugin.messages.text("image.reference_required"),
        )
        await save("bot", [dict(other, attachment_id="deleted-attachment")])
        await start_turn("after-deleted-image")
        self.assertEqual(
            await star.codex_edit_image(event, "Change it again"),
            plugin.messages.text("image.reference_unreadable"),
        )
        self.assertEqual(len(self.requests), 3)

    async def test_failed_edit_never_generates_or_uses_cached_account(self):
        self.provider._source_id = "same"
        await self.collect()
        star, event = await self.image_entrypoints()
        source = plugin.Image.fromBytes(sample_png())
        event.get_messages = lambda: [source]

        async def check(key, prompt="Night scene"):
            self.assertEqual(
                await star.codex_edit_image(event, prompt),
                plugin.messages.text(key, limit=32_000),
            )
            event.send.assert_not_awaited()

        await check("image.no_account")
        account = self.output[-1]._codex_image_account
        token = image_generation.tool_invocation.set(
            image_generation.ToolInvocation(account, 120)
        )
        self.addCleanup(image_generation.tool_invocation.reset, token)
        star.config["image_account"] = "other"
        await check("image.account_restricted")
        star.config.update(image_account="", image_enabled=False)
        await check("image.disabled")
        star.config["image_enabled"] = True
        with patch.object(image_generation, "read_edit_image") as read_image:
            for prompt in ("  ", "x" * 32_001):
                await check("image.edit_prompt", prompt)
            read_image.assert_not_awaited()
        for parts, error in (
            ([Reply(id="old", chain=[source])], "image.reference_required"),
            ([source, source], "image.reference_required"),
            ([plugin.Image.fromBytes(b"invalid")], "image.reference_unreadable"),
            (
                [plugin.Image.fromFileSystem("/missing/reference.png")],
                "image.reference_unreadable",
            ),
        ):
            event.get_messages = lambda parts=parts: parts
            await check(error)
        self.assertEqual(self.requested(), ["same"])
        event.get_messages = lambda: [source]
        self.outcomes["same"] = [401, 403]
        await check("image.forbidden")
        self.assertEqual(
            await star.codex_generate_image(event, "Try a new image instead"),
            plugin.messages.text("image.forbidden"),
        )
        self.assertEqual(self.requested(), ["same", "same", "same"])
        first, retry = [request for _, request in self.requests[1:]]
        self.assertEqual(str(first.url), f"{oauth.CODEX_BASE}/images/edits")
        self.assertEqual(retry.url, first.url)
        self.assertEqual(retry.content, first.content)
        self.assertNotEqual(
            retry.headers["authorization"], first.headers["authorization"]
        )

    async def test_vision_question_receives_text_without_an_edit(self):
        await self.collect()
        star, event = await self.image_entrypoints()
        image = plugin.Image.fromBytes(sample_png("purple"))
        event.get_messages = lambda: [image]
        tools = ToolSet(
            tools=[
                llm_tools.get_func(name)
                for name in (
                    image_generation.TOOL_NAME,
                    image_generation.EDIT_TOOL_NAME,
                )
            ]
        )
        question = "这张图里有什么？"
        request = plugin.ProviderRequest(
            prompt=question, image_urls=[image.file], func_tool=tools
        )
        self.requests.clear()
        await star.prepare_image_tool(event, request)
        reply = await self.provider.text_chat(
            prompt=question, image_urls=request.image_urls, func_tool=request.func_tool
        )
        await star.remember_image_account(event, reply)
        self.assertTrue(reply.completion_text)
        self.assertFalse(reply.tools_call_name)
        [(_, chat)] = self.requests
        self.assertEqual(str(chat.url), f"{oauth.CODEX_BASE}/responses")
        payload = json.loads(chat.content)
        self.assertIn("input_image", str(payload["input"]))
        self.assertEqual(payload["tool_choice"], "auto")
        [tool] = payload["tools"]
        self.assertEqual(tool["name"], image_generation.EDIT_TOOL_NAME)
        self.assertEqual(
            set(tool["parameters"]["properties"]), {"prompt", "image_only"}
        )
        event.send.assert_not_awaited()

    async def test_image_uses_actual_chat_account_even_after_refresh_or_refusal(self):
        self.outcomes["local"] = ["quota"]
        await self.collect()
        account = self.output[-1]._codex_image_account
        self.assertEqual(account.source_id, "other")
        png = sample_png()
        self.outcomes["other"] = [401, image_response(png), 403]
        star, event = await self.image_entrypoints()
        star.config["image_size"] = "1024x1536"
        prompt = "Draw a cat " + "x" * 32_000
        await star.draw(event, prompt)
        component = event.send.await_args.args[0].chain[0]
        self.assertEqual(component.file, "base64://" + b64encode(png).decode())
        self.assertEqual(self.requested(), ["local", "other", "other", "other"])
        first, second = [request for _, request in self.requests[-2:]]
        self.assertEqual(str(first.url), f"{oauth.CODEX_BASE}/images/generations")
        for request in (first, second):
            payload = json.loads(request.content)
            self.assertNotIn("images", payload)
            self.assertEqual(payload["model"], "gpt-image-2")
            self.assertEqual(payload["size"], "auto")
            self.assertEqual(payload["prompt"], prompt)
        self.assertEqual(first.headers["accept"], "application/json")
        self.assertEqual(first.headers["chatgpt-account-id"], "b")
        self.assertEqual(second.headers["chatgpt-account-id"], "b")
        self.assertNotEqual(
            first.headers["authorization"], second.headers["authorization"]
        )
        with self.assertRaisesRegex(image_generation.ImageError, "image.forbidden"):
            await image_generation.generate(self.provider, account, prompt)
        self.assertEqual(
            self.requested(), ["local", "other", "other", "other", "other"]
        )

        source = self.coordinator.source("other")
        source["key"] = json.dumps(
            {
                "access_token": jwt("different"),
                "account_id": "different",
                "refresh_token": "different-refresh",
                "expires": 9999999999,
            }
        )
        with self.assertRaisesRegex(
            image_generation.ImageError, "image.account_changed"
        ):
            await image_generation.generate(self.provider, account, prompt)
        self.assertEqual(len(self.requests), 5)

    async def test_image_entries_distinguish_429_errors_without_account_fallback(self):
        self.outcomes["local"] = [429]
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(self.coordinator.account_view("local")["status"], "ready")
        account = self.output[-1]._codex_image_account
        chat_request = self.requests[-1][1]
        star, event = await self.image_entrypoints()
        token = image_generation.tool_invocation.set(
            image_generation.ToolInvocation(account, 120)
        )
        try:
            for body, key in (
                (b'{"error":{"type":"usage_limit_reached"}}', "image.usage_limit"),
                (b'{"error":{"code":"rate_limit_exceeded"}}', "image.rate_limit"),
                (b"<html>Too Many Requests</html>", "image.rate_limit"),
            ):
                with self.subTest(key=key, body=body):
                    self.outcomes["other"] = [
                        httpx.Response(429, stream=httpx.ByteStream(body))
                        for _ in range(2)
                    ]
                    start = len(self.requests)
                    await star.draw(event, "Draw a cat")
                    self.assertEqual(
                        event.send.await_args.args[0].chain[0].text,
                        plugin.messages.text(key),
                    )
                    event.send.reset_mock()
                    self.assertEqual(
                        await star.codex_generate_image(event, "Draw a cat"),
                        plugin.messages.text(key),
                    )
                    event.send.assert_not_awaited()
                    self.assertEqual(self.requested()[start:], ["other", "other"])
                    for _, request in self.requests[start:]:
                        self.assertEqual(
                            str(request.url), f"{oauth.CODEX_BASE}/images/generations"
                        )
                        for header in ("authorization", "chatgpt-account-id"):
                            self.assertEqual(
                                request.headers[header], chat_request.headers[header]
                            )
        finally:
            image_generation.tool_invocation.reset(token)
        self.refresh.assert_not_awaited()

    async def test_image_never_refreshes_replacement_login(self):
        self.outcomes["local"] = ["quota"]
        await self.collect()
        account = self.output[-1]._codex_image_account
        self.assertEqual(account.source_id, "other")
        lock = self.coordinator.source_lock("other")
        replacement = {
            "access_token": jwt("replacement"),
            "account_id": "replacement",
            "refresh_token": "replacement-refresh",
            "expires": 9999999999,
        }
        real_get = self.coordinator.get_snapshot
        relogin = None
        holding_lock = False
        sent_accounts = []
        login_started = asyncio.Event()

        async def replace_login():
            login_started.set()
            await self.registry.save_login(
                "other", "Replacement", replacement, creating=False
            )

        async def reject_image(request):
            nonlocal relogin, holding_lock
            sent_accounts.append(request.headers["chatgpt-account-id"])
            await lock.acquire()
            holding_lock = True
            relogin = asyncio.create_task(replace_login())
            await login_started.wait()
            return httpx.Response(401)

        @asynccontextmanager
        async def source_transport(snapshot):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(reject_image)
            ) as client:
                yield client, {"chatgpt-account-id": snapshot.account_id}

        def release_lock():
            nonlocal holding_lock
            if holding_lock:
                holding_lock = False
                lock.release()

        async def release_before_refresh(source_id, **kwargs):
            if kwargs.get("force_refresh"):
                asyncio.get_running_loop().call_soon(release_lock)
            return await real_get(source_id, **kwargs)

        try:
            with (
                patch.object(self.provider, "source_transport", source_transport),
                patch.object(self.coordinator, "get_snapshot", release_before_refresh),
                self.assertRaisesRegex(
                    image_generation.ImageError, "image.account_changed"
                ),
            ):
                await asyncio.wait_for(
                    image_generation.generate(self.provider, account, "Draw a cat"),
                    timeout=10,
                )
        finally:
            release_lock()
            if relogin is not None:
                await relogin
        self.refresh.assert_not_awaited()
        self.assertEqual(sent_accounts, ["b"])
        self.assertEqual(
            self.coordinator.read_snapshot("other").account_id, "replacement"
        )

    async def test_image_tool_rejects_incomplete_and_corrupt_png(self):
        self.outcomes["local"] = ["quota"]
        await self.collect()
        account = self.output[-1]._codex_image_account
        png = sample_png()
        idat = png.index(b"IDAT")
        length = int.from_bytes(png[idat - 4 : idat], "big")
        empty_data = compress(b"")
        chunk = b"IDAT" + empty_data
        missing_pixels = (
            png[: idat - 4]
            + len(empty_data).to_bytes(4, "big")
            + chunk
            + crc32(chunk).to_bytes(4, "big")
            + png[idat + 8 + length :]
        )
        corrupt = bytearray(png)
        corrupt[idat + 4] ^= 1
        self.outcomes["other"] = [
            image_response(png[:8]),
            image_response(png[:-4]),
            image_response(bytes(corrupt)),
            image_response(missing_pixels),
            image_response(png),
            image_response(png),
        ]
        star, event = await self.image_entrypoints()
        token = image_generation.tool_invocation.set(
            image_generation.ToolInvocation(account, 120)
        )
        try:
            for _ in range(4):
                result = await star.codex_generate_image(event, "Draw a cat")
                self.assertEqual(result, plugin.messages.text("image.failed"))
                event.send.assert_not_awaited()
            with patch.object(image_generation, "MAX_IMAGE_PIXELS", 5):
                result = await star.codex_generate_image(event, "Draw a cat")
                self.assertEqual(result, plugin.messages.text("image.failed"))
                event.send.assert_not_awaited()
            prompt = "Draw a cat in a wide landscape composition"
            result = await star.codex_generate_image(event, prompt)
        finally:
            image_generation.tool_invocation.reset(token)
        self.assertEqual(result, plugin.messages.text("image.sent"))
        payload = json.loads(self.requests[-1][1].content)
        self.assertEqual(payload["size"], "auto")
        self.assertEqual(payload["prompt"], prompt)
        self.assertEqual(
            event.send.await_args.args[0].chain[0].file,
            "base64://" + b64encode(png).decode(),
        )

    async def test_image_command_and_tool_share_the_session_deadline(self):
        self.outcomes["local"] = ["quota"]
        await self.collect()
        account = self.output[-1]._codex_image_account
        self.outcomes["other"] = ["wait", "wait", "wait"]
        limit = 1
        runner = {"config": {"misc": {"tool_call_timeout": limit}}}
        star, event = await self.image_entrypoints({"agent": runner})
        expected = plugin.messages.text("image.timeout")
        await asyncio.wait_for(star.draw(event, "Draw a cat"), timeout=limit)
        self.assertEqual(event.send.await_args.args[0].chain[0].text, expected)
        event.send.reset_mock()
        star.context.get_config = lambda *, umo: {"agent_runner": runner}
        token = image_generation.tool_invocation.set(
            image_generation.ToolInvocation(account, limit)
        )
        try:
            result = await asyncio.wait_for(
                star.codex_generate_image(event, "Draw a cat"), timeout=limit
            )
            self.assertEqual(result, expected)
            runner["config"]["misc"]["tool_call_timeout"] = 300
            result = await asyncio.wait_for(
                star.codex_generate_image(event, "Draw a cat"), timeout=limit
            )
        finally:
            image_generation.tool_invocation.reset(token)
        self.assertEqual(result, expected)
        event.send.assert_not_awaited()
        self.assertEqual(
            self.requested(), ["local", "other", "other", "other", "other"]
        )

    async def test_all_disabled_is_actionable_without_reenabling(self):
        for sid in ("local", "same", "other"):
            await self.registry.edit(sid, enabled=False)
        with self.assertRaises(provider_routing.RoutingExhaustedError) as ctx:
            await self.collect()
        self.assertEqual(
            [reason for _, reason in ctx.exception.failures], ["disabled"] * 3
        )
        self.assertEqual(self.requests, [])
        self.assertTrue(all(not source["enable"] for source in self.registry.owned()))

    async def test_fixed_mode_never_switches(self):
        await self.registry.edit("local", routing_mode="fixed", enabled=False)
        with self.assertRaises(store.ProviderDisabledError):
            await self.collect()
        self.assertEqual(self.requests, [])

    async def test_unlogged_and_expired_without_refresh_skip_without_http(self):
        await self.registry.edit("local", enabled=False)
        for creds, reason in (
            ({}, "not_logged_in"),
            (
                {"access_token": jwt("a"), "expires": 1, "account_id": "a"},
                "reauth_required",
            ),
        ):
            self.coordinator.source("same")["key"] = json.dumps(creds)
            self.requests.clear()
            await self.collect()
            self.assertEqual(self.requested(), ["other"])
            self.assertEqual(self.coordinator.account_view("same")["status"], reason)

    async def test_preferred_device_precedes_local_and_no_recursive_fallback(self):
        self.provider._source_id = "other"
        await self.registry.edit("other", routing_mode="auto")
        self.outcomes["other"] = ["network", "network"]
        await self.collect()
        self.assertEqual(self.requested(), ["other", "other", "local"])

    async def test_network_retries_share_budget_across_accounts(self):
        self.outcomes = {"local": ["network"] * 4, "other": ["network"] * 4}
        with self.assertRaises(provider_routing.RoutingExhaustedError):
            await self.collect(limit=3)
        self.assertEqual(self.requested(), ["local", "local", "other"])

    async def test_rate_limit_falls_back_without_subscription_cooldown(self):
        self.outcomes["local"] = [429]
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(self.coordinator.account_view("local")["status"], "ready")
        self.usage.assert_not_awaited()

    async def test_credential_refresh_cannot_reset_the_attempt_budget(self):
        await self.registry.edit("local", enabled=False)
        self.outcomes["same"] = [401]
        with self.assertRaises(provider_routing.RoutingExhaustedError) as ctx:
            await self.collect(limit=1)
        self.assertEqual(ctx.exception.reason, "attempt_limit")
        self.assertEqual(self.requested(), ["same"])
        self.refresh.assert_not_awaited()

    async def test_quota_lookup_does_not_block_next_source(self):
        self.outcomes["local"] = ["quota"]

        async def wait_for_usage(*args):
            await asyncio.Event().wait()

        self.usage.side_effect = wait_for_usage
        async with asyncio.timeout(STARTUP_WINDOW):
            await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")
        self.assertEqual(self.coordinator.account_view("same")["status"], "cooling")

    async def test_open_stream_may_think_past_startup_deadline(self):
        self.outcomes["local"] = ["slow"]
        with patch.object(provider_module, "ROUTING_TIMEOUT_SECONDS", STARTUP_WINDOW):
            await self.collect()
        self.assertEqual(self.requested(), ["local"])
        self.assertEqual(self.output[-1].completion_text, "local")

    async def test_next_source_keeps_original_startup_deadline(self):
        self.outcomes["local"] = ["slow"]
        self.outcomes["other"] = ["wait"]

        async def rate_limited_after_open(provider, stream, tools, **kwargs):
            async for _ in stream:
                response = httpx.Response(429, request=httpx.Request("POST", "/"))
                raise httpx.HTTPStatusError(
                    "rate limited", request=response.request, response=response
                )
            yield  # pragma: no cover

        with (
            patch.object(provider_module, "ROUTING_TIMEOUT_SECONDS", STARTUP_WINDOW),
            patch.object(
                provider_module.ProviderOpenAICodex,
                "_consume_stream",
                new=rate_limited_after_open,
            ),
            self.assertRaises(provider_module.StreamInterrupted),
        ):
            await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])

    def test_replayed_history_fits_a_stateless_backend(self):
        long_id = "call_" + "x" * 80
        get_origin = getattr(self.provider, "get_replay_origin", None)
        reasoning = {
            "type": self.provider._REASONING_STATE_TYPE,
            "items": [
                {"type": "reasoning", "id": "rs_1", "summary": [], "status": "done"},
                {
                    "type": "reasoning",
                    "id": "rs_2",
                    "summary": [],
                    "encrypted_content": "sealed",
                },
            ],
        }
        items = self.provider._convert_chat_messages_to_response_input(
            [
                {"role": "system", "content": "rules"},
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "",
                            "encrypted": json.dumps(reasoning),
                            "replay_origin": get_origin() if get_origin else None,
                        },
                        {"type": "text", "text": "calling"},
                    ],
                    "tool_calls": [
                        {
                            "id": long_id,
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": long_id, "content": "done"},
            ]
        )
        self.assertEqual(items[0]["role"], "developer")
        reasoning_items = [item for item in items if item["type"] == "reasoning"]
        self.assertEqual(
            reasoning_items,
            [{"type": "reasoning", "summary": [], "encrypted_content": "sealed"}],
        )
        self.assertFalse(any("id" in item for item in items))
        call_ids = {item["call_id"] for item in items if "call_id" in item}
        self.assertEqual(len(call_ids), 1)
        self.assertEqual(len(call_ids.pop()), 64)

    @unittest.skipUnless(
        hasattr(plugin.ProviderOpenAICodex, "get_replay_origin"),
        "Origin-scoped history requires AstrBot's replay_origin API",
    )
    async def test_reasoning_round_trip_uses_the_wire_model(self):
        item = {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "sealed",
            "summary": [{"type": "summary_text", "text": "Plan"}],
        }
        done = {"type": "response.output_item.done", "output_index": 0, "item": item}
        model = "session-model"
        for streamed, override in (
            (False, None),
            (True, None),
            (False, "override-model"),
        ):
            with self.subTest(override=override, streamed=streamed):
                self.provider.provider_config["custom_extra_body"] = (
                    {"model": override} if override else {}
                )
                self.outcomes["local"] = [
                    completed([], done) if streamed else completed([item])
                ]
                response = await self.provider.text_chat(prompt="Explain", model=model)
                wire_model = json.loads(self.requests[-1][1].content)["model"]
                self.assertEqual(wire_model, override or model)
                self.provider.provider_config["custom_extra_body"] = {}
                self.assertEqual(
                    response.replay_origin,
                    self.provider.get_replay_origin(model=wire_model),
                )
                part = response.to_think_part().model_dump()
                history = [
                    {
                        "role": "assistant",
                        "content": [part, {"type": "text", "text": "Answer"}],
                    }
                ]
                for selected in (wire_model, self.provider.get_model()):
                    await self.provider.text_chat(
                        prompt="Continue", contexts=history, model=selected
                    )
                    sent = json.loads(self.requests[-1][1].content)["input"]
                    self.assertEqual(
                        [
                            i["encrypted_content"]
                            for i in sent
                            if i["type"] == "reasoning"
                        ],
                        ["sealed"] if selected == wire_model else [],
                    )
                    self.assertTrue(any(i.get("content") == "Answer" for i in sent))
                part.pop("replay_origin")
                await self.provider.text_chat(
                    prompt="Legacy", contexts=history, model=wire_model
                )
                self.assertNotIn("sealed", self.requests[-1][1].content.decode())

    async def test_session_names_prompt_cache_key(self):
        self.provider._prepare_chat_payload = AsyncMock(
            return_value=({"model": "test-model", "input": []}, None)
        )
        async for item in self.provider.text_chat_stream(
            prompt="test", session_id="platform:FriendMessage:42"
        ):
            self.output.append(item)
        request = self.requests[-1][1]
        key = codex_request.prompt_cache_key(
            "platform:FriendMessage:42", {"model": "test-model"}
        )
        self.assertEqual(json.loads(request.content)["prompt_cache_key"], key)
        self.assertEqual(request.headers["session-id"], key)
        self.assertEqual(request.headers["thread-id"], key)

    async def test_bad_request_does_not_rotate(self):
        self.outcomes["local"] = [400]
        with self.assertRaises(BadRequestError):
            await self.collect()
        self.assertEqual(self.requested(), ["local"])

    async def test_plain_403_preserves_credentials_and_next_inference(self):
        for source_id in ("local", "same"):
            self.provider._source_id = source_id
            for body in FORBIDDEN_BODIES:
                with self.subTest(source=source_id, body=body):
                    before = deepcopy(self.conf)
                    login_before = deepcopy(self.login)
                    views = {
                        sid: self.coordinator.account_view(sid)
                        for sid in ("local", "same", "other")
                    }
                    self.requests.clear()
                    self.outcomes[source_id] = [httpx.Response(403, **body)]
                    with self.assertRaises(PermissionDeniedError):
                        await self.collect()
                    self.assertEqual(self.requested(), [source_id])
                    self.refresh.assert_not_awaited()
                    self.assertEqual(self.conf, before)
                    self.assertEqual(getattr(self.conf, "saved", 0), 0)
                    self.assertEqual(self.login, login_before)
                    self.assertEqual(
                        {sid: self.coordinator.account_view(sid) for sid in views},
                        views,
                    )
                    self.assertTrue(self.transports_released())
                    await self.collect()
                    self.assertEqual(self.requested(), [source_id, source_id])
                    self.assertEqual(self.output[-1].completion_text, source_id)
                    self.refresh.assert_not_awaited()

    async def test_catalog_403_falls_back_without_affecting_inference(self):
        for source_id in ("local", "same"):
            self.provider._source_id = source_id
            for body in FORBIDDEN_BODIES:
                with self.subTest(source=source_id, body=body):
                    before = deepcopy(self.conf)
                    login_before = deepcopy(self.login)
                    view = self.coordinator.account_view(source_id)
                    self.catalog_requests.clear()
                    self.catalog_outcomes = [httpx.Response(403, **body)]
                    self.assertEqual(
                        await self.provider.get_models(), oauth.CODEX_FALLBACK_MODELS
                    )
                    self.assertEqual(len(self.catalog_requests), 1)
                    self.refresh.assert_not_awaited()
                    self.assertEqual(self.conf, before)
                    self.assertEqual(getattr(self.conf, "saved", 0), 0)
                    self.assertEqual(self.login, login_before)
                    self.assertEqual(self.coordinator.account_view(source_id), view)
                    self.assertTrue(self.transports_released())
                    self.requests.clear()
                    await self.collect()
                    self.assertEqual(self.requested(), [source_id])
                    self.assertEqual(self.output[-1].completion_text, source_id)
                    self.refresh.assert_not_awaited()

    async def test_usage_403_is_not_a_credential_failure(self):
        for body in FORBIDDEN_BODIES:
            with self.subTest(body=body):
                before = deepcopy(self.conf)
                view = self.coordinator.account_view("same")
                self.catalog_requests.clear()
                self.catalog_outcomes = [httpx.Response(403, **body) for _ in range(2)]
                with patch.object(oauth, "fetch_rate_limits", new=FETCH_RATE_LIMITS):
                    with self.assertRaises(httpx.HTTPStatusError):
                        await usage_service.fetch_source_usage("same")
                    message = await usage_service.build_usage_message("same")
                self.assertEqual(message, "额度查询失败，请稍后重试。")
                self.refresh.assert_not_awaited()
                self.assertEqual(self.conf, before)
                self.assertEqual(self.coordinator.account_view("same"), view)

    async def test_usage_401_refreshes_once_and_retries(self):
        token = self.coordinator.read_snapshot("same").access_token
        self.catalog_outcomes = [
            httpx.Response(401, json={"error": {"code": "token_expired"}}),
            httpx.Response(200, json=USAGE_BODY),
        ]
        with patch.object(oauth, "fetch_rate_limits", new=FETCH_RATE_LIMITS):
            usage = await usage_service.fetch_source_usage("same")
        self.assertEqual(usage["windows"][0]["used_percent"], 25.0)
        self.refresh.assert_awaited_once()
        self.assertEqual(
            [r.headers["authorization"] for r in self.catalog_requests],
            ["Bearer " + token, "Bearer " + token + "-new"],
        )

        self.refresh.reset_mock()
        self.catalog_requests.clear()
        self.coordinator.forget("same")
        self.catalog_outcomes = [httpx.Response(401) for _ in range(2)]
        with patch.object(oauth, "fetch_rate_limits", new=FETCH_RATE_LIMITS):
            message = await usage_service.build_usage_message("same")
        self.assertEqual(message, "凭据已失效，请在插件详情页重新登录。")
        self.refresh.assert_awaited_once()
        self.assertEqual(len(self.catalog_requests), 2)

    async def test_explicit_auth_failures_refresh_and_retry(self):
        self.provider._source_id = "same"
        for catalog in (False, True):
            for status, body in AUTH_FAILURES:
                with self.subTest(catalog=catalog, status=status, body=body):
                    token = self.coordinator.read_snapshot("same").access_token
                    self.refresh.reset_mock()
                    if catalog:
                        self.catalog_requests.clear()
                        self.catalog_outcomes = [httpx.Response(status, **body)]
                        self.assertEqual(
                            await self.provider.get_models(), ["live-model"]
                        )
                        requests = self.catalog_requests
                    else:
                        self.requests.clear()
                        self.outcomes["same"] = [httpx.Response(status, **body)]
                        await self.collect()
                        self.assertEqual(self.output[-1].completion_text, "same")
                        requests = [request for _, request in self.requests]
                    self.refresh.assert_awaited_once()
                    self.assertEqual(len(requests), 2)
                    self.assertEqual(
                        [request.headers["authorization"] for request in requests],
                        ["Bearer " + token, "Bearer " + token + "-new"],
                    )
                    self.assertEqual(
                        self.coordinator.account_view("same")["status"], "ready"
                    )
                    self.assertTrue(self.transports_released())

    async def test_repeated_invalid_token_requires_reauthentication(self):
        self.provider._source_id = "same"
        self.outcomes["same"] = [
            httpx.Response(403, json={"error": {"code": "invalid_token"}})
            for _ in range(2)
        ]
        with self.assertRaises(store.ReauthenticationRequiredError):
            await self.collect()
        self.assertEqual(self.requested(), ["same", "same"])
        self.refresh.assert_awaited_once()
        with self.assertRaises(store.ReauthenticationRequiredError):
            await self.collect()
        self.assertEqual(self.requested(), ["same", "same"])
        self.assertEqual(
            self.coordinator.account_view("same")["status"], "reauth_required"
        )
        self.assertTrue(self.transports_released())

    async def test_rejected_local_login_points_to_the_host_after_refresh(self):
        await self.registry.edit("local", routing_mode="fixed")

        def write_refresh(login, refreshed):
            self.login.update(refreshed)
            return True

        self.coordinator.local_store.write_refresh = write_refresh
        self.outcomes["local"] = [401, 401]
        for _ in range(2):
            with self.assertRaisesRegex(store.ReauthenticationRequiredError, "主机"):
                await self.collect(public=True)
        self.assertEqual(self.requested(), ["local", "local"])

    async def test_catalog_invalid_grant_refresh_failure_requires_reauthentication(
        self,
    ):
        self.provider._source_id = "same"
        self.catalog_outcomes = [httpx.Response(400, json={"error": "invalid_grant"})]
        self.refresh.side_effect = store.ReauthenticationRequiredError(
            "refresh rejected"
        )
        self.assertEqual(await self.provider.get_models(), oauth.CODEX_FALLBACK_MODELS)
        self.refresh.assert_awaited_once()
        self.assertEqual(len(self.catalog_requests), 1)
        self.assertEqual(
            self.coordinator.account_view("same")["status"], "reauth_required"
        )
        with self.assertRaises(store.ReauthenticationRequiredError):
            await self.collect()
        self.assertEqual(self.requests, [])
        self.assertTrue(self.transports_released())

    async def test_output_then_failure_returns_terminal_error_without_replay(self):
        self.outcomes["local"] = ["partial"]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local"])
        self.assertTrue(self.output[0].is_chunk)
        self.assertEqual(self.output[-1].role, "err")

    async def run_with_fallback(self, primary_stream):
        runner = object.__new__(ToolLoopAgentRunner)
        runner.provider = self.provider
        runner._primary_provider = self.provider
        runner.req = ProviderRequest(prompt="test")
        runner.fallback_providers = [
            SimpleNamespace(
                provider_config={"id": "must-not-run"}, get_model=lambda: "fallback"
            )
        ]
        runner._fallback_context_limits = {}
        runner.run_context = SimpleNamespace(
            messages=[{"role": "user", "content": "test"}]
        )
        runner._is_stop_requested = lambda: False
        runner._sanitize_malformed_tool_calls = lambda response: None

        attempts = []

        async def iterate(**kwargs):
            attempts.append(runner.provider)
            async for item in primary_stream:
                yield item

        runner._iter_llm_responses = iterate
        output = [item async for item in runner._iter_llm_responses_with_fallback()]
        self.assertEqual(attempts, [self.provider])
        return output

    async def test_nonstreaming_runner_stops_only_ambiguous_delivery(self):
        self.addCleanup(runtime.astrbot_image_bridge.install(runtime.PROVIDER_TYPE))
        self.provider.provider_config["type"] = runtime.PROVIDER_TYPE
        fallback = copy(self.provider)
        fallback.provider_config = {**self.provider.provider_config, "id": "backup"}
        broken = httpx.Response(
            200,
            text="data: {invalid\n\n",
            headers={"content-type": "text/event-stream"},
        )
        compressed = httpx.Response(
            200,
            stream=httpx.ByteStream(b"invalid gzip"),
            headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
        )
        filtered = httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"type":"response.output_item.added","item":{"type":"web_search_call"}}\n\n'
                'data: {"type":"response.incomplete","response":{"status":"incomplete",'
                '"incomplete_details":{"reason":"content_filter"}}}\n\n'
            ),
        )
        for outcome, expected, count in (
            (broken, "err", 1),
            (compressed, "err", 1),
            (filtered, "err", 1),
            (400, "assistant", 2),
        ):
            self.requests.clear()
            self.outcomes["local"] = [outcome]
            runner = ToolLoopAgentRunner()
            await runner.reset(
                self.provider,
                ProviderRequest(prompt="test"),
                ContextWrapper(context=None),
                FunctionToolExecutor(),
                BaseAgentRunHooks(),
                streaming=False,
                fallback_providers=[fallback],
            )
            async for _ in runner.step():
                pass
            self.assertEqual(len(self.requests), count)
            self.assertEqual(runner.final_llm_resp.role, expected)

    async def test_outer_astrbot_runner_does_not_fallback_after_partial_output(self):
        self.outcomes["local"] = ["partial"]
        self.provider._prepare_chat_payload = AsyncMock(
            return_value=({"model": "test-model", "input": []}, None)
        )
        output = await self.run_with_fallback(
            self.provider.text_chat_stream(prompt="test")
        )
        self.assertEqual(output[-1].role, "err")
        self.assertEqual(self.requested(), ["local"])

    async def test_streaming_runner_does_not_fallback_after_argument_delivery(self):
        observer = Mock(return_value=None)
        result = await self.run_with_fallback(self.tool_quota_stream(observer=observer))
        self.assert_interrupted_stream(result)
        observer.assert_called_once()
        self.assertEqual(self.requested(), ["local"])

    async def test_consumer_close_releases_active_transport_immediately(self):
        self.provider._prepare_chat_payload = AsyncMock(
            return_value=({"model": "test-model", "input": []}, None)
        )
        stream = self.provider.text_chat_stream(prompt="test")
        first = await anext(stream)
        self.assertTrue(first.is_chunk)
        await stream.aclose()
        self.assertTrue(self.transports_released())

    async def test_local_account_change_does_not_clear_other_entry_cooldown(self):
        self.outcomes["local"] = ["quota"]
        await self.collect()
        self.login = {**self.login, "account_id": "c", "access_token": jwt("c")}
        self.assertEqual(self.coordinator.account_view("same")["status"], "cooling")
        self.assertEqual(self.coordinator.account_view("local")["status"], "ready")

    async def test_startup_deadline_cannot_cancel_a_consumer_after_first_output(self):
        self.provider._prepare_chat_payload = AsyncMock(
            return_value=({"model": "test-model", "input": []}, None)
        )
        with patch.object(provider_module, "ROUTING_TIMEOUT_SECONDS", STARTUP_WINDOW):
            stream = self.provider.text_chat_stream(prompt="test")
            await anext(stream)
            done = asyncio.Event()
            asyncio.get_running_loop().call_later(STARTUP_WINDOW * 2, done.set)
            await done.wait()
            await stream.aclose()
        self.assertEqual(self.requested(), ["local"])

    async def test_disable_during_retry_skips_source_and_keeps_budget(self):
        self.outcomes["local"] = [503]

        async def disable():
            await self.registry.edit("local", enabled=False)

        self.on_sleep = disable
        await self.collect()
        self.assertEqual(self.requested(), ["local", "other"])

    async def check_teardown_during_retry(self, close):
        self.outcomes["local"] = [503]
        self.on_sleep = close
        stream = self.provider._stream_from_source(
            "local", {"model": "test-model", "input": []}, None, request_max_retries=2
        )
        with self.assertRaises(provider_module.CredentialSourceError):
            async for _ in stream:
                self.fail("A retired lease retried its POST")
        self.assertEqual(self.requested(), ["local"])

    async def test_terminate_during_retry_prevents_new_posts(self):
        await self.check_teardown_during_retry(self.provider.terminate)

    async def test_shutdown_during_retry_prevents_new_posts(self):
        await self.check_teardown_during_retry(
            self.coordinator.http_transports.shutdown
        )

    async def test_proxy_switch_during_retry_prevents_posts_on_the_old_route(self):
        async def change_proxy():
            self.coordinator.source("local")["proxy"] = "http://replacement.invalid"

        await self.check_teardown_during_retry(change_proxy)

    async def test_relogin_during_retry_invalidates_even_an_identical_login(self):
        async def invalidate():
            await self.coordinator.http_transports.invalidate("local")

        await self.check_teardown_during_retry(invalidate)

    async def test_disable_inflight_does_not_interrupt_response(self):
        async def disable(sid):
            await self.registry.edit(sid, enabled=False)

        self.on_request = disable
        await self.collect()
        self.assertEqual(self.requested(), ["local"])
        self.assertEqual(self.output[-1].completion_text, "local")

    async def test_cancellation_is_not_fallback(self):
        self.outcomes["local"] = ["cancel"]
        with self.assertRaises(asyncio.CancelledError):
            await self.collect()
        self.assertEqual(self.requested(), ["local"])
        self.assertTrue(self.transports_released())

    async def test_startup_timeout_is_shared_and_closes_transport(self):
        self.outcomes["local"] = ["wait"]
        with patch.object(provider_module, "ROUTING_TIMEOUT_SECONDS", STARTUP_WINDOW):
            await self.collect(public=True)
        self.assert_interrupted_stream(self.output)
        self.assertTrue(self.transports_released())

    async def test_auth_refresh_once_then_skip_until_reauthorization(self):
        await self.registry.edit("local", enabled=False)
        self.outcomes["same"] = [401, 401]
        await self.collect()
        self.assertEqual(self.requested(), ["same", "same", "other"])
        self.assertEqual(self.refresh.await_count, 1)
        self.assertEqual(
            self.coordinator.account_view("same")["status"], "reauth_required"
        )
        await self.registry.edit("same", enabled=False)
        await self.registry.edit("same", enabled=True)
        self.assertEqual(
            self.coordinator.account_view("same")["status"], "reauth_required"
        )
        await self.collect()
        self.assertEqual(self.requested()[-1], "other")
        self.assertEqual(self.refresh.await_count, 1)

    async def test_temporary_forced_refresh_failure_recovers_on_next_chat(self):
        await self.registry.edit("local", enabled=False)
        successful_refresh = self.refresh.side_effect
        self.refresh.side_effect = store.CredentialRefreshError("Retry the request.")
        self.outcomes["same"] = [401]
        await self.collect()
        self.assertEqual(self.requested(), ["same", "other"])
        self.assertEqual(self.coordinator.status("same").state, "degraded")

        self.refresh.side_effect = successful_refresh
        self.outcomes["same"] = [401]
        await self.collect()
        self.assertEqual(self.requested(), ["same", "other", "same", "same"])
        self.assertEqual(self.coordinator.status("same").state, "ready")
        self.assertEqual(self.refresh.await_count, 2)
        self.assertTrue(self.transports_released())

    async def test_failed_forced_refresh_does_not_reuse_rejected_token(self):
        await self.registry.edit("local", enabled=False)
        self.refresh.side_effect = store.ReauthenticationRequiredError("token rejected")
        self.outcomes["same"] = [401]
        await self.collect()
        self.assertEqual(self.requested(), ["same", "other"])
        self.assertEqual(
            self.coordinator.account_view("same")["status"], "reauth_required"
        )

    async def test_concurrent_requests_keep_clients_and_bindings_isolated(self):
        self.outcomes["local"] = [503, 503]
        await asyncio.gather(self.collect(), self.collect())
        for sid, request in self.requests:
            self.assertEqual(
                request.headers["chatgpt-account-id"], "b" if sid == "other" else "a"
            )
        self.assertEqual(self.provider._source_id, "local")

    async def test_routing_api_validates_and_rolls_back(self):
        with request_context({"source_id": "other", "routing_mode": "auto"}):
            result = payload(await web_api._handle_provider_update())
        self.assertEqual(result["provider"]["routing_mode"], "auto")
        for value in (None, False, 1, [], {}, "random"):
            with request_context({"source_id": "other", "routing_mode": value}):
                self.assertEqual(
                    (await web_api._handle_provider_update()).status_code, 400
                )
        with (
            patch.object(
                self.conf, "save_config_async", new=AsyncMock(side_effect=OSError)
            ),
            self.assertRaises(store.CredentialPersistenceError),
        ):
            await self.registry.edit("other", routing_mode="fixed")
        self.assertEqual(self.registry.routing_mode("other"), "auto")

    async def test_cancelled_policy_save_rolls_back_both_fields(self):
        before = deepcopy(self.conf)
        with (
            patch.object(
                self.conf,
                "save_config_async",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.registry.edit("other", enabled=False, routing_mode="auto")
        self.assertEqual(self.conf, before)
        self.assertTrue(self.registry.enabled("other"))
        self.assertEqual(self.registry.routing_mode("other"), "fixed")

    async def test_service_tier_applies_to_codex_chat_and_ignores_other_endpoints(
        self,
    ):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit("local", routing_mode="fixed")
        for tier, expected in (
            ("standard", None),
            ("priority", "priority"),
            ("ultrafast", "ultrafast"),
        ):
            with self.subTest(tier=tier):
                await self.registry.edit("local", service_tier=tier)
                self.requests.clear()
                await self.collect(public=True)
                self.assertEqual(len(self.requests), 1)
                body = json.loads(self.requests[0][1].content)
                if expected is None:
                    self.assertNotIn("service_tier", body)
                else:
                    self.assertEqual(body["service_tier"], expected)

        # Tool-call follow-up turns also apply the serving account's service_tier,
        # while image generation/edit, scoped search, usage, and models do not.
        await self.registry.edit("local", service_tier="ultrafast")
        self.requests.clear()
        self.catalog_requests.clear()
        await self.provider.get_models()
        self.assertEqual(len(self.catalog_requests), 1)
        self.assertNotIn("service_tier", str(self.catalog_requests[0].url))

        star, event = await self.image_entrypoints()
        star.context.get_registered_star = lambda _: star
        tool = copy(llm_tools.get_func(image_generation.TOOL_NAME))
        tool.handler = star.codex_generate_image
        self.addCleanup(runtime.astrbot_image_bridge.install(runtime.PROVIDER_TYPE))
        call = {
            "type": "function_call",
            "name": tool.name,
            "call_id": "draw-tier",
            "arguments": json.dumps({"prompt": "Skyline", "image_only": False}),
        }
        self.requests.clear()
        self.outcomes["local"] = [
            completed([call]),
            image_response(sample_png()),
            "ok",
        ]
        runner = ToolLoopAgentRunner()
        context = ContextWrapper(
            context=SimpleNamespace(event=event, context=star.context)
        )
        await runner.reset(
            self.provider,
            ProviderRequest(
                prompt="Draw skyline and describe it", func_tool=ToolSet(tools=[tool])
            ),
            context,
            FunctionToolExecutor(),
            BaseAgentRunHooks(),
        )
        for _ in range(2):
            async for _ in runner.step():
                pass
        self.assertTrue(runner.done())
        chat_bodies = [
            json.loads(req.content)
            for _, req in self.requests
            if req.url.path.endswith("/responses")
        ]
        image_bodies = [
            json.loads(req.content)
            for _, req in self.requests
            if req.url.path.endswith("/images/generations")
        ]
        self.assertEqual(len(chat_bodies), 2)
        self.assertEqual(len(image_bodies), 1)
        self.assertTrue(all(b.get("service_tier") == "ultrafast" for b in chat_bodies))
        self.assertNotIn("service_tier", image_bodies[0])

    async def test_service_tier_follows_binding_default_and_fallback_without_bleed(
        self,
    ):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit("local", routing_mode="auto", service_tier="priority")
        await self.registry.edit("other", routing_mode="fixed", service_tier="standard")

        # 1. Model binding selects bound account's tier.
        await self.registry.update_routing("other", model_id="model")
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["other"])
        self.assertNotIn("service_tier", json.loads(self.requests[-1][1].content))

        # 2. Unpinned model follows default account's tier when default changes.
        await self.registry.update_routing(None, model_id="model")
        await self.registry.update_routing("local")
        await self.collect(public=True)
        self.assertEqual(self.requested()[-1], "local")
        self.assertEqual(
            json.loads(self.requests[-1][1].content)["service_tier"], "priority"
        )

        await self.registry.update_routing("other")
        await self.registry.edit("other", service_tier="ultrafast")
        await self.collect(public=True)
        self.assertEqual(self.requested()[-1], "other")
        self.assertEqual(
            json.loads(self.requests[-1][1].content)["service_tier"], "ultrafast"
        )

        # 3. Real A -> B fallback: A sends priority, B omits service_tier when standard.
        await self.registry.update_routing("local")
        await self.registry.edit("other", service_tier="standard")
        self.requests.clear()
        self.outcomes["local"] = ["network", "network"]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local", "local", "other"])
        self.assertEqual(
            json.loads(self.requests[0][1].content)["service_tier"], "priority"
        )
        self.assertEqual(
            json.loads(self.requests[1][1].content)["service_tier"], "priority"
        )
        self.assertNotIn("service_tier", json.loads(self.requests[2][1].content))

        # 4. Fallback to Ultrafast account sends ultrafast and keeps concurrent requests isolated.
        await self.registry.edit("other", service_tier="ultrafast")
        self.requests.clear()
        self.outcomes["local"] = ["quota"]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(
            json.loads(self.requests[0][1].content)["service_tier"], "priority"
        )
        self.assertEqual(
            json.loads(self.requests[1][1].content)["service_tier"], "ultrafast"
        )

    async def test_provider_service_tier_overrides_legacy_model_extra_body_and_keeps_effort(
        self,
    ):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        legacy_extra = {
            "service_tier": "priority",
            "reasoning": {"effort": "high"},
        }
        self.provider.provider_config["custom_extra_body"] = deepcopy(legacy_extra)

        await self.registry.edit("local", routing_mode="fixed", service_tier="standard")
        self.requests.clear()
        await self.collect(public=True)
        standard_body = json.loads(self.requests[-1][1].content)
        self.assertNotIn("service_tier", standard_body)
        self.assertEqual(standard_body["reasoning"]["effort"], "high")
        self.assertEqual(
            self.provider.provider_config["custom_extra_body"], legacy_extra
        )

        await self.registry.edit("local", service_tier="ultrafast")
        self.requests.clear()
        await self.collect(public=True)
        ultrafast_body = json.loads(self.requests[-1][1].content)
        self.assertEqual(ultrafast_body["service_tier"], "ultrafast")
        self.assertEqual(ultrafast_body["reasoning"]["effort"], "high")
        self.assertEqual(
            self.provider.provider_config["custom_extra_body"], legacy_extra
        )

    async def test_rejected_service_tier_does_not_downgrade_or_switch_accounts(self):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit(
            "local", name="Primary", routing_mode="auto", service_tier="ultrafast"
        )
        await self.registry.edit("other", routing_mode="fixed", service_tier="standard")

        rejections = (
            httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Invalid service_tier 'ultrafast'",
                        "param": "service_tier",
                    }
                },
            ),
            httpx.Response(
                403,
                json={
                    "detail": {
                        "code": "unsupported_service_tier",
                        "message": "Ultrafast is not supported on this account",
                    }
                },
            ),
            httpx.Response(
                200,
                text="data: "
                + json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp-fail",
                            "status": "failed",
                            "error": {
                                "code": "unsupported_service_tier",
                                "param": "service_tier",
                                "message": "Ultrafast is not enabled",
                            },
                        },
                    }
                )
                + "\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        )
        for rejection in rejections:
            with self.subTest(status=rejection.status_code):
                self.requests.clear()
                self.outcomes["local"] = [rejection]
                with self.assertRaises(store.ServiceTierUnsupportedError) as ctx:
                    await self.collect(public=True)
                self.assertEqual(self.requested(), ["local"])
                self.assertIn("Primary", str(ctx.exception))
                self.assertIn("test-model", str(ctx.exception))
                self.assertIn("Ultrafast", str(ctx.exception))
                self.assertIn("Plugin Views → providers", str(ctx.exception))
                self.assertEqual(
                    self.coordinator.account_view("local")["status"], "ready"
                )

        # Contrast: quota exhaustion still marks cooling and falls back to other's tier.
        self.requests.clear()
        self.outcomes["local"] = [
            httpx.Response(
                429,
                json={
                    "error": {
                        "code": "usage_limit_reached",
                        "message": "ultrafast quota limit reached",
                    }
                },
            )
        ]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertNotIn("service_tier", json.loads(self.requests[-1][1].content))
        self.assertEqual(self.coordinator.account_view("local")["status"], "cooling")

    async def test_service_tier_api_validates_preserves_and_rolls_back(self):
        with request_context({"source_id": "other", "service_tier": "priority"}):
            result = payload(await web_api._handle_provider_update())
        self.assertEqual(result["provider"]["service_tier"], "priority")
        with request_context({"source_id": "other", "name": "Renamed"}):
            preserved = payload(await web_api._handle_provider_update())
        self.assertEqual(preserved["provider"]["service_tier"], "priority")
        for value in (None, False, 1, [], {}, "fast", "default"):
            with request_context({"source_id": "other", "service_tier": value}):
                self.assertEqual(
                    (await web_api._handle_provider_update()).status_code, 400
                )
        with (
            patch.object(
                self.conf, "save_config_async", new=AsyncMock(side_effect=OSError)
            ),
            self.assertRaises(store.CredentialPersistenceError),
        ):
            await self.registry.edit("other", service_tier="ultrafast")
        self.assertEqual(self.registry.service_tier("other"), "priority")

    async def test_service_tier_adapts_per_model_catalog_without_mutating_config(self):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit(
            "local", routing_mode="fixed", service_tier="ultrafast"
        )
        self.catalog_outcomes = [
            httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "slug": "model-ultra",
                            "service_tiers": [
                                {"id": "priority"},
                                {"id": "ultrafast"},
                            ],
                        },
                        {
                            "slug": "model-fast",
                            "service_tiers": [{"id": "priority"}],
                        },
                        {
                            "slug": "model-empty",
                            "service_tiers": [],
                        },
                        {
                            "slug": "model-unknown",
                        },
                    ]
                },
            )
        ]

        async def send(model, *, stream=True):
            self.provider._prepare_chat_payload = AsyncMock(
                return_value=({"model": model, "input": []}, None)
            )
            if stream:
                async for _ in self.provider.text_chat_stream(prompt="hi"):
                    pass
            else:
                await self.provider.text_chat(prompt="hi")
            return json.loads(self.requests[-1][1].content)

        # Ultrafast -> Fast -> Ultrafast -> Empty (omitted) -> Unknown (keeps ultrafast)
        bodies = [
            await send("model-ultra", stream=True),
            await send("model-fast", stream=False),
            await send("model-ultra", stream=False),
            await send("model-empty", stream=True),
            await send("model-unknown", stream=True),
        ]
        self.assertEqual(bodies[0]["service_tier"], "ultrafast")
        self.assertEqual(bodies[1]["service_tier"], "priority")
        self.assertEqual(bodies[2]["service_tier"], "ultrafast")
        self.assertNotIn("service_tier", bodies[3])
        self.assertEqual(bodies[4]["service_tier"], "ultrafast")
        self.assertEqual(len(self.catalog_requests), 1)
        self.assertEqual(self.registry.service_tier("local"), "ultrafast")

    async def test_service_tier_catalog_is_account_scoped_and_recalculated_on_fallback(
        self,
    ):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit("local", routing_mode="auto", service_tier="ultrafast")
        await self.registry.edit(
            "other", routing_mode="fixed", service_tier="ultrafast"
        )

        # The CLI cache can outlive a login switch. Only its reasoning levels are used.
        home = Path(self.enterContext(TemporaryDirectory()))
        (home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "test-model",
                            "service_tiers": [{"id": "ultrafast"}],
                            "supported_reasoning_levels": [{"effort": "max"}],
                        }
                    ]
                }
            )
        )
        oauth.set_codex_home(home)
        self.addCleanup(oauth.set_codex_home, None)
        self.enterContext(patch.dict(oauth._catalog_efforts, clear=True))
        self.catalog_outcomes = [
            httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "slug": "test-model",
                            "service_tiers": [{"id": tier}],
                            "supported_reasoning_levels": [{"effort": "high"}],
                        }
                    ]
                },
            )
            for tier in ("priority", "ultrafast")
        ]
        self.outcomes["local"] = ["quota"]
        await self.collect(public=True)
        self.assertEqual(self.requested(), ["local", "other"])
        self.assertEqual(
            [r.headers["chatgpt-account-id"] for r in self.catalog_requests], ["a", "b"]
        )
        self.assertEqual(oauth.supported_efforts("test-model"), ("max",))
        self.assertEqual(
            json.loads(self.requests[0][1].content)["service_tier"], "priority"
        )
        self.assertEqual(
            json.loads(self.requests[1][1].content)["service_tier"], "ultrafast"
        )

    async def test_tier_cache_survives_restart_until_expiry_or_rejection(self):
        oauth._save_tiers("a", {"model": ("priority",)})
        oauth._catalog_service_tiers.clear()
        self.assertIsNone(oauth._cached_tiers("b"))
        self.assertEqual(
            await oauth.ensure_service_tier_catalog("model", "new-token", "a"),
            ("priority",),
        )
        with patch.object(
            oauth.time, "time", return_value=oauth.time.time() + oauth._TIER_TTL + 1
        ):
            self.assertIsNone(oauth._cached_tiers("a"))
        oauth.invalidate_tiers("new-token", "a")
        self.assertIsNone(oauth._cached_tiers("a"))

    async def test_catalog_pending_and_failure_are_route_scoped(self):
        async def lookup(source, proxy):
            return await oauth.ensure_service_tier_catalog(
                "model", "token", "a", proxy, source_id=source
            )

        self.catalog_outcomes = [
            httpx.Response(200, json={"models": [{"slug": "model"}]}),
            httpx.Response(200, json={"error": "offline"}),
            httpx.Response(500),
        ] + [
            httpx.Response(
                200, json={"models": [{"slug": "model", "service_tiers": []}]}
            )
        ]
        await asyncio.gather(
            lookup("one", "p"),
            lookup("one", "p"),
            lookup("two", "p"),
            lookup("one", "q"),
        )
        self.assertEqual(len(self.catalog_requests), 3)
        self.assertIsNone(await lookup("one", "p"))
        self.assertIsNone(await lookup("two", "p"))
        self.assertEqual(await lookup("two", "q"), ())
        self.assertEqual(len(self.catalog_requests), 4)

    async def test_standard_skips_catalog_and_cold_start_shares_fetch_and_backoff(self):
        self.coordinator.default_source_factory = runtime._build_default_source_config
        await self.registry.migrate()
        await self.registry.edit("other", routing_mode="fixed", service_tier="standard")
        await self.registry.update_routing("other", model_id="model")

        await self.collect(public=True)
        self.assertNotIn("service_tier", json.loads(self.requests[-1][1].content))
        self.assertEqual(len(self.catalog_requests), 0)

        # Cold-start failure backs off without refreshing credentials and keeps preferred tier.
        await self.registry.edit("other", service_tier="priority")
        self.catalog_outcomes = [httpx.Response(500, json={"error": "boom"})]
        await self.collect(public=True)
        await self.collect(public=True)
        self.assertEqual(len(self.catalog_requests), 1)
        self.assertEqual(
            json.loads(self.requests[-1][1].content)["service_tier"], "priority"
        )
        self.refresh.assert_not_awaited()

        # Concurrent cold-start requests on a new account share one catalog fetch.
        oauth._catalog_fetch_failed_until.clear()
        self.catalog_requests.clear()
        self.catalog_outcomes = [
            httpx.Response(
                200,
                json={"models": [{"slug": "test-model", "service_tiers": []}]},
            )
        ]
        await self.provider.initialize()
        await copy(self.provider).initialize()
        self.assertEqual(len(runtime._background), 1)
        self.provider.preload_tiers("other")
        self.assertEqual(len(runtime._background), 2)
        await asyncio.gather(
            *runtime._background, self.collect(public=True), self.collect(public=True)
        )
        self.assertEqual(len(self.catalog_requests), 1)
        self.assertNotIn("service_tier", json.loads(self.requests[-1][1].content))
        self.assertNotIn("service_tier", json.loads(self.requests[-2][1].content))


if __name__ == "__main__":
    unittest.main()
