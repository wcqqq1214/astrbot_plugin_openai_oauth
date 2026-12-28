"""Exercise stream retries through the real SDK SSE parser without network access."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, patch

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
ASTRBOT_ROOT = Path(os.environ.get("ASTRBOT_ROOT") or PLUGIN_ROOT.parent / "AstrBot")
sys.path[:0] = [str(ASTRBOT_ROOT), str(PLUGIN_ROOT.parent)]
os.chdir(ASTRBOT_ROOT)

import httpx
from aiohttp import web
from astrbot.core.agent.tool import FunctionTool, ToolSet
from openai import APIError, AsyncOpenAI, AsyncStream
from openai.types.responses import Response

module = importlib.import_module(f"{PLUGIN_ROOT.name}.main")
credential_store = importlib.import_module(f"{module.__package__}.src.credential_store")
oauth = importlib.import_module(f"{module.__package__}.src.oauth")
provider_module = importlib.import_module(f"{module.__package__}.src.provider")
codex_request = importlib.import_module(f"{module.__package__}.src.codex_request")

OVERLOAD = {
    "error": {
        "message": "Our servers are currently overloaded. Please try again later."
    }
}
SUCCESS = [
    {"type": "response.output_text.delta", "delta": "ok"},
    {
        "type": "response.completed",
        "response": {"id": "success", "status": "completed", "output": []},
    },
]


class StreamRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_dictionary_stream_matches_sdk_request_and_extension_events(self):
        captured = []
        extension = {
            "type": "codex.rate_limits",
            "rate_limits": {"primary": {"used_percent": 8}},
        }

        def handle(request):
            captured.append(request)
            return httpx.Response(
                200,
                text="".join(
                    f"data: {json.dumps(event)}\n\n" for event in [extension, *SUCCESS]
                ),
                headers={"content-type": "text/event-stream"},
            )

        body = {
            "model": "test-model",
            "stream": True,
            "store": False,
            "prompt_cache_key": "room",
            "reasoning": {"effort": "high", "summary": "auto"},
            "include": ["reasoning.encrypted_content"],
            "input": [
                {"type": "message", "role": "developer", "content": "instructions"},
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "示例"},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,AA==",
                        },
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call",
                    "name": "lookup",
                    "arguments": "{}",
                },
                {"type": "function_call_output", "call_id": "call", "output": "result"},
            ],
            "tools": [
                {
                    "type": "function",
                    "name": "lookup",
                    "parameters": {"type": "object"},
                    "strict": False,
                }
            ],
            "tool_choice": "auto",
        }
        headers = {"session-id": "room", "thread-id": "room"}
        async with AsyncOpenAI(
            api_key="test",
            default_headers={"OpenAI-Beta": "responses=experimental"},
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ) as client:
            # Match AstrBot's SDK parameter discovery. Older versions accept
            # prompt_cache_key only through the extra request body.
            supported = inspect.signature(client.responses.create).parameters
            standard = {k: v for k, v in body.items() if k in supported}
            extra = {k: v for k, v in body.items() if k not in supported}
            async with await client.responses.create(
                **standard,
                extra_body={**extra, "backend_option": True},
                extra_headers=headers,
            ) as typed:
                typed_events = [e async for e in typed]
            async with await module.ProviderOpenAICodex._create_sse(
                client, {**body, "backend_option": True}, headers
            ) as plain:
                events = [e async for e in plain]
        self.assertEqual(events, [extension, *SUCCESS])
        self.assertEqual(typed_events[1].delta, events[1]["delta"])
        first, second = captured
        self.assertEqual(first.url, second.url)
        self.assertEqual(first.method, second.method)
        self.assertEqual(json.loads(first.content), json.loads(second.content))
        for key in (
            *headers,
            "accept",
            "user-agent",
            "content-type",
            "openai-beta",
            "authorization",
        ):
            self.assertEqual(first.headers[key], second.headers[key])

    async def run_stream(
        self,
        attempts,
        *,
        limit=None,
        before_attempt=None,
        payload=None,
        tools=None,
        service_tier=None,
        custom_extra_body=None,
        close_error=None,
    ):
        requests = []
        self.headers = []
        responses = []
        output = []

        class EventBody(httpx.AsyncByteStream):
            def __init__(self, events):
                self.events = events

            async def __aiter__(self):
                for event in self.events:
                    if isinstance(event, asyncio.Event):
                        event.set()
                        await asyncio.Event().wait()
                    if isinstance(event, BaseException):
                        raise event
                    yield f"data: {json.dumps(event)}\n\n".encode()

            async def aclose(self):
                if close_error:
                    raise close_error("fixture")

        def handle(request):
            self.assertTrue(all(response.is_closed for response in responses))
            requests.append(json.loads(request.content))
            self.headers.append(request.headers)
            attempt = attempts[min(len(requests) - 1, len(attempts) - 1)]
            if isinstance(attempt, int):
                response = httpx.Response(
                    attempt, json={"error": {"message": "Service unavailable"}}
                )
            else:
                response = httpx.Response(
                    200,
                    stream=EventBody(attempt),
                    headers={"content-type": "text/event-stream"},
                )
            responses.append(response)
            return response

        provider = object.__new__(module.ProviderOpenAICodex)
        provider.provider_config = {
            "custom_extra_body": (
                custom_extra_body
                if custom_extra_body is not None
                else {"reasoning_effort": "low"}
            )
        }
        provider.default_params = ["model", "input", "store"]
        error = None
        async with AsyncOpenAI(
            api_key="test",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ) as client:
            with mock.patch.object(
                asyncio, "sleep", new_callable=mock.AsyncMock
            ) as sleep:
                try:
                    async for item in provider._query_stream(
                        client,
                        payload or {"model": "test", "input": [], "store": True},
                        tools,
                        request_max_retries=limit,
                        session_effort="high",
                        service_tier=service_tier,
                        before_attempt=before_attempt,
                    ):
                        output.append(item)
                except (
                    APIError,
                    provider_module.StreamInterrupted,
                    asyncio.CancelledError,
                    credential_store.CredentialError,
                ) as exc:
                    error = exc
        self.assertTrue(all(response.is_closed for response in responses))
        return requests, output, error, [call.args[0] for call in sleep.await_args_list]

    async def test_overload_then_success(self):
        requests, output, error, delays = await self.run_stream([[OVERLOAD], SUCCESS])
        self.assertIsNone(error)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(requests[1]["reasoning"]["effort"], "high")
        self.assertFalse(requests[1]["store"])
        self.assertEqual(output[-1].completion_text, "ok")
        self.assertEqual(delays, [1])

    async def test_fast_stream_preserves_typed_terminal_response(self):
        message = {
            "type": "message",
            "id": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
        terminal = {
            "type": "response.completed",
            "response": {
                "id": "reply",
                "status": "completed",
                "output": [message],
                "usage": {"input_tokens": 100, "output_tokens": 4},
                "backend_extension": "kept",
            },
        }
        _, items, error, _ = await self.run_stream([[SUCCESS[0], terminal]])
        self.assertIsNone(error)
        self.assertEqual([x.completion_text for x in items], ["ok", "ok"])
        raw = items[-1].raw_completion
        self.assertIsInstance(raw, Response)
        self.assertEqual(raw.output[0].content[0].text, "ok")
        self.assertEqual(raw.usage.input_tokens, 100)
        self.assertEqual(raw.backend_extension, "kept")

    async def test_empty_terminal_keeps_sdk_item_and_usage_types(self):
        events = [
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "message",
                    "id": "msg",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": "ok", "annotations": []}
                    ],
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "reply",
                    "status": "completed",
                    "output": [],
                    "usage": {"input_tokens": 100, "output_tokens": 4},
                },
            },
        ]

        async def typed(client, body, headers):
            return await client.responses.create(
                model=body["model"],
                input=body["input"],
                stream=True,
                extra_body=body,
                extra_headers=headers,
            )

        with mock.patch.object(
            module.ProviderOpenAICodex, "_create_sse", staticmethod(typed)
        ):
            _, baseline, error, _ = await self.run_stream([events])
            self.assertIsNone(error)
        _, actual, error, _ = await self.run_stream([events])
        self.assertIsNone(error)
        before, after = baseline[-1].raw_completion, actual[-1].raw_completion
        self.assertIsInstance(after, dict)
        self.assertEqual(after.keys(), before.keys())
        self.assertEqual(type(after["output"][0]), type(before["output"][0]))
        self.assertEqual(type(after["usage"]), type(before["usage"]))
        self.assertEqual(after["output"][0].content[0].text, "ok")
        self.assertEqual(after["usage"].input_tokens, 100)

    async def test_unobserved_function_arguments_are_private_until_delivery(self):
        item = {
            "type": "function_call",
            "name": "lookup",
            "id": "item",
            "call_id": "call",
            "arguments": "",
        }
        added = {"type": "response.output_item.added", "item": item}
        tools = ToolSet(
            tools=[FunctionTool(name="lookup", description="Lookup", parameters={})]
        )
        for event in (
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "item",
                "delta": '{"x":',
            },
            {"type": "response.output_item.done", "item": {**item, "arguments": "{}"}},
        ):
            with self.subTest(event=event["type"]):
                requests, output, error, delays = await self.run_stream(
                    [[added, event, OVERLOAD], SUCCESS], tools=tools
                )
                self.assertIsNone(error)
                self.assertEqual(len(requests), 2)
                self.assertEqual(delays, [1])
                self.assertEqual(output[-1].completion_text, "ok")
                self.assertFalse(output[-1].tools_call_ids)

                requests, output, error, delays = await self.run_stream(
                    [[added, event], SUCCESS], tools=tools, limit=2
                )
                self.assertIsInstance(error, provider_module.StreamInterrupted)
                self.assertEqual((len(requests), output, delays), (1, [], []))

    async def test_clean_eof_without_terminal_never_looks_like_empty_completion(self):
        for events in ([], [{"type": "response.created", "response": {"id": "r"}}]):
            requests, output, error, delays = await self.run_stream(
                [events, SUCCESS], limit=2
            )
            self.assertIsInstance(error, provider_module.StreamInterrupted)
            self.assertEqual((len(requests), output, delays), (1, [], []))

    async def test_hosted_tools_prevent_retry(self):
        for exposed in (
            {"type": "response.output_item.added", "item": {"type": "web_search_call"}},
            {
                "type": "response.output_item.done",
                "item": {"type": "image_generation_call"},
            },
            {"type": "response.web_search_call.searching"},
        ):
            with self.subTest(event=exposed["type"]):
                requests, _, error, delays = await self.run_stream(
                    [[exposed, OVERLOAD], SUCCESS]
                )
                self.assertIsInstance(error, provider_module.StreamInterrupted)
                self.assertEqual(len(requests), 1)
                self.assertEqual(delays, [])

    async def test_failed_snapshot_blocks_only_hosted_tool_replay(self):
        failure = {
            "status": "failed",
            "error": {"code": "server_error", "message": "fixture"},
        }
        local = {"type": "function_call", "arguments": "{}"}
        for kind in ("response.failed", "response.incomplete", "response.completed"):
            with self.subTest(kind=kind):
                output = [local, {"type": "web_search_call", "status": "completed"}]
                event = {"type": kind, "response": {**failure, "output": output}}
                requests, result, error, delays = await self.run_stream(
                    [[event], SUCCESS], limit=2
                )
                self.assertIsInstance(error, provider_module.StreamInterrupted)
                self.assertEqual((len(requests), result, delays), (1, [], []))

        for output in ([], None, [local], [{"type": "reasoning"}]):
            with self.subTest(output=output):
                event = {
                    "type": "response.failed",
                    "response": {**failure, "output": output},
                }
                requests, result, error, delays = await self.run_stream(
                    [[event], SUCCESS], limit=2
                )
                self.assertIsNone(error)
                self.assertEqual(len(requests), 2)
                self.assertEqual(result[-1].completion_text, "ok")
                self.assertEqual(delays, [1])

    async def test_sdk_error_envelope_preserves_hosted_snapshot_boundary(self):
        # The SDK raises APIError for a top-level error before yielding the event.
        event = {
            "type": "error",
            "error": {"code": "server_error", "message": "fixture"},
            "response": {
                "output": [{"type": "web_search_call", "status": "completed"}]
            },
        }
        for close_error in (None, httpx.CloseError, OSError, httpx.ReadError):
            with self.subTest(close_error=close_error):
                requests, result, error, delays = await self.run_stream(
                    [[event], SUCCESS], limit=2, close_error=close_error
                )
                self.assertIsInstance(error, provider_module.StreamInterrupted)
                self.assertEqual((len(requests), result, delays), (1, [], []))

    async def test_sdk_close_error_cannot_turn_cancel_into_retry(self):
        requests, result, error, delays = await self.run_stream(
            [[asyncio.CancelledError()], SUCCESS], limit=2, close_error=httpx.CloseError
        )
        self.assertIsInstance(error, asyncio.CancelledError)
        self.assertEqual((len(requests), result, delays), (1, [], []))

    async def test_cancel_before_first_frame_even_if_sdk_close_fails(self):
        reading = asyncio.Event()
        task = asyncio.create_task(
            self.run_stream([[reading], SUCCESS], limit=2, close_error=httpx.CloseError)
        )
        async with asyncio.timeout(3):
            await reading.wait()
            task.cancel()
            requests, result, error, delays = await task
        self.assertIsInstance(error, asyncio.CancelledError)
        self.assertEqual((len(requests), result, delays), (1, [], []))

    async def test_sdk_close_error_preserves_nonretryable_rejection(self):
        event = {"type": "error", "error": {"code": "invalid_request_error"}}
        for close_error in (
            httpx.CloseError,
            httpx.ReadError,
            OSError,
            ConnectionResetError,
        ):
            with self.subTest(close_error=close_error):
                requests, result, error, delays = await self.run_stream(
                    [[event], SUCCESS], limit=2, close_error=close_error
                )
                self.assertIsInstance(error, APIError)
                self.assertEqual(error.body, event["error"])
                self.assertEqual((len(requests), result, delays), (1, [], []))

    async def test_close_error_does_not_replace_completion_or_cancellation(self):
        close = AsyncStream.close

        async def disconnected(stream):
            await close(stream)
            raise httpx.CloseError("synthetic disconnect during cleanup")

        with mock.patch.object(AsyncStream, "close", disconnected):
            requests, output, error, _ = await self.run_stream([SUCCESS])
            self.assertIsNone(error)
            self.assertEqual(output[-1].completion_text, "ok")
            self.assertEqual(len(requests), 1)
            requests, _, error, _ = await self.run_stream([[asyncio.CancelledError()]])
            self.assertIsInstance(error, asyncio.CancelledError)
            self.assertEqual(len(requests), 1)
            requests, _, error, _ = await self.run_stream([[OVERLOAD]], limit=1)
            self.assertIsInstance(error, APIError)
            self.assertEqual(error.body, OVERLOAD["error"])
            self.assertEqual(len(requests), 1)

    async def test_cancel_during_done_drain_closes_the_response(self):
        await self._check_tail_cleanup(cancel=True, fail_close=False)

    async def test_done_drain_close_failure_cannot_mask_external_cancel(self):
        await self._check_tail_cleanup(cancel=True, fail_close=True)

    async def test_done_drain_deadline_and_close_failure_preserve_answer(self):
        await self._check_tail_cleanup(cancel=False, fail_close=True)

    async def test_peer_close_failure_cannot_mask_cancel_during_close(self):
        await self._check_tail_cleanup(cancel=True, fail_close=True, peer_close=True)

    async def test_cancel_different_reader_before_terminal_even_if_close_fails(self):
        for error in (OSError, httpx.ReadError, httpx.CloseError):
            with self.subTest(error=error):
                await self._check_tail_cleanup(
                    cancel=True, fail_close=True, during_read=error
                )

    async def _check_tail_cleanup(
        self, *, cancel, fail_close, peer_close=False, during_read=None
    ):
        draining = asyncio.Event()
        closed = asyncio.Event()

        class StuckTail(httpx.AsyncByteStream):
            async def __aiter__(self):
                for event in SUCCESS[:1] if during_read else SUCCESS:
                    yield f"data: {json.dumps(event)}\n\n".encode()
                if not during_read:
                    yield b"data: [DONE]\n\n"
                draining.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()
                if during_read:
                    raise during_read("fixture")
                if peer_close:
                    draining.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        raise httpx.CloseError("fixture")
                if fail_close:
                    raise httpx.CloseError("fixture")

        def handle(request):
            return httpx.Response(
                200,
                stream=StuckTail(),
                headers={
                    "content-type": "text/event-stream",
                    "connection": "close" if peer_close else "keep-alive",
                },
            )

        provider = object.__new__(module.ProviderOpenAICodex)
        provider.provider_config = {}
        provider.default_params = ["model", "input", "store"]
        async with AsyncOpenAI(
            api_key="test",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ) as client:
            stream = provider._query_stream(
                client, {"model": "test", "input": []}, None
            )
            self.assertTrue((await anext(stream)).is_chunk)
            final = asyncio.create_task(anext(stream))
            async with asyncio.timeout(2):
                await draining.wait()
                if cancel:
                    final.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await final
                    self.assertTrue(final.cancelled())
                else:
                    self.assertEqual((await final).completion_text, "ok")
                    self.assertEqual(final.cancelling(), 0)
            self.assertTrue(closed.is_set())

    async def test_peer_close_skips_drain_but_always_closes_the_stream(self):
        class Tail(httpx.AsyncByteStream):
            def __init__(self):
                self.calls = []

            async def __aiter__(self):
                for event in SUCCESS:
                    yield f"data: {json.dumps(event)}\n\n".encode()
                self.calls.append("drain")
                yield b"data: [DONE]\n\n"

            async def aclose(self):
                self.calls.append("close")

        for version, connection, drain in (
            (b"HTTP/1.1", "keep-alive, ClOsE", False),
            (b"HTTP/1.0", "close", False),
            (b"HTTP/1.1", "keep-alive, x-close", True),
            (b"HTTP/2", "close", True),
        ):
            with self.subTest(version=version, connection=connection):
                tail = Tail()
                response = httpx.Response(
                    200,
                    stream=tail,
                    headers=[
                        ("content-type", "text/event-stream"),
                        ("connection", "other"),
                        ("connection", connection),
                    ],
                    extensions={"http_version": version},
                )
                provider = object.__new__(module.ProviderOpenAICodex)
                provider.provider_config = {}
                provider.default_params = ["model", "input", "store"]
                async with AsyncOpenAI(
                    api_key="test",
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(mock.Mock(return_value=response))
                    ),
                ) as client:
                    items = [
                        item
                        async for item in provider._query_stream(
                            client, {"model": "test", "input": []}, None
                        )
                    ]
                self.assertEqual(items[-1].completion_text, "ok")
                self.assertEqual(tail.calls, ["drain", "close"] if drain else ["close"])

    async def test_terminal_tail_and_done_are_drained_but_a_stuck_eof_is_bounded(self):
        sockets = []
        release = asyncio.Event()

        async def respond(request):
            await request.read()
            sockets.append(request.transport)
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            try:
                payload = "".join(
                    f"data: {json.dumps(event)}\n\n" for event in SUCCESS
                ).encode()
                if len(sockets) == 2:
                    payload += b"data: [DONE]\n\n"
                await stream.write(payload)
                if len(sockets) == 1:
                    await stream.write(b'data: {"type":"response.metadata"}\n\n')
                if len(sockets) == 3:
                    await stream.write(b"data: [DO")
                    await asyncio.sleep(0.005)
                    await stream.write(b"NE]\n\n")
                if len(sockets) == 4:
                    await stream.write(b"data: [DONE]\n\n")
                if len(sockets) in (4, 5):
                    await release.wait()
                await stream.write_eof()
            except ConnectionError:
                pass
            return stream

        app = web.Application()
        app.router.add_post("/responses", respond)
        server = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
        await server.setup()
        self.addAsyncCleanup(server.cleanup)
        self.addCleanup(release.set)
        await web.TCPSite(server, "127.0.0.1", 0).start()
        provider = object.__new__(module.ProviderOpenAICodex)
        provider.provider_config = {}
        provider.default_params = ["model", "input", "store"]
        async with AsyncOpenAI(
            api_key="test",
            max_retries=0,
            base_url=f"http://127.0.0.1:{server.addresses[0][1]}",
            http_client=httpx.AsyncClient(trust_env=False),
        ) as client:
            for count in range(6):
                async with asyncio.timeout(3):
                    items = [
                        item
                        async for item in provider._query_stream(
                            client,
                            {"model": "test", "input": []},
                            None,
                            request_max_retries=1,
                        )
                    ]
                self.assertEqual(items[-1].completion_text, "ok")
                if count == 4:
                    release.set()
        self.assertIs(sockets[0], sockets[1])
        self.assertIs(sockets[1], sockets[2])
        self.assertIs(sockets[2], sockets[3])
        self.assertIsNot(sockets[3], sockets[4])
        self.assertIsNot(sockets[4], sockets[5])

    async def test_prompt_cache_key_names_the_codex_session(self):
        requests, _, error, _ = await self.run_stream(
            [SUCCESS],
            payload={"model": "test", "input": [], "prompt_cache_key": "conv-1"},
        )
        self.assertIsNone(error)
        self.assertEqual(requests[0]["prompt_cache_key"], "conv-1")
        self.assertEqual(self.headers[0]["session-id"], "conv-1")
        self.assertEqual(self.headers[0]["thread-id"], "conv-1")

        requests, _, _, _ = await self.run_stream([SUCCESS])
        self.assertNotIn("prompt_cache_key", requests[0])
        self.assertNotIn("session-id", self.headers[0])

    async def test_session_effort_the_model_does_not_list_is_skipped(self):
        oauth.remember_catalog(
            {
                "models": [
                    {
                        "slug": "limited",
                        "supported_reasoning_levels": [{"effort": "low"}],
                    }
                ]
            }
        )
        self.addCleanup(oauth._catalog_efforts.clear)
        requests, _, error, _ = await self.run_stream(
            [SUCCESS], payload={"model": "limited", "input": []}
        )
        self.assertIsNone(error)
        # The model's own "low" setting applies instead of the session's "high".
        self.assertEqual(requests[0]["reasoning"]["effort"], "low")

    async def test_requests_encrypted_reasoning_and_summary(self):
        requests, _, _, _ = await self.run_stream([SUCCESS])
        self.assertEqual(requests[0]["include"], ["reasoning.encrypted_content"])
        self.assertEqual(
            requests[0]["reasoning"], {"effort": "high", "summary": "auto"}
        )

    async def test_reasoning_off_requests_no_reasoning_state(self):
        payloads = {"reasoning": {"effort": "none"}, "include": ["x"]}
        extra_body = {}
        codex_request.request_reasoning_state(payloads, extra_body)
        self.assertEqual(extra_body, {"reasoning": {"effort": "none"}})
        self.assertEqual(payloads, {"include": ["x"]})

    async def test_output_items_carry_reasoning_and_parallel_calls(self):
        def call(index, item_id, call_id, name, arguments):
            return {
                "type": "response.output_item.done",
                "output_index": index,
                "item": {
                    "type": "function_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": name,
                    "arguments": arguments,
                    "status": "completed",
                },
            }

        events = [
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs_1",
                "summary_index": 0,
                "delta": "Plan",
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "Plan"}],
                    "encrypted_content": "sealed",
                },
            },
            call(2, "fc_2", "call_b", "b", '{"y": 2}'),
            call(1, "fc_1", "call_a", "a", '{"x": 1}'),
            {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": []},
            },
        ]
        tools = mock.Mock(openai_schema=mock.Mock(return_value=[]))
        _, output, error, _ = await self.run_stream([events], tools=tools)
        self.assertIsNone(error)
        final = output[-1]
        self.assertEqual(final.tools_call_name, ["a", "b"])
        self.assertEqual(final.tools_call_args, [{"x": 1}, {"y": 2}])
        self.assertEqual(final.tools_call_ids, ["call_a", "call_b"])
        self.assertEqual(final.reasoning_content, "Plan")
        state = json.loads(final.reasoning_signature)
        self.assertEqual(state["items"][0]["encrypted_content"], "sealed")

    async def test_parallel_argument_deltas_follow_their_item(self):
        def added(item_id, call_id, name):
            return {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": name,
                    "arguments": "",
                },
            }

        def delta(item_id, text):
            return {
                "type": "response.function_call_arguments.delta",
                "item_id": item_id,
                "delta": text,
            }

        events = [
            added("fc_1", "call_a", "a"),
            added("fc_2", "call_b", "b"),
            delta("fc_1", '{"x":'),
            delta("fc_2", '{"y": 2}'),
            delta("fc_1", " 1}"),
            {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": []},
            },
        ]
        _, output, error, _ = await self.run_stream([events])
        self.assertIsNone(error)
        self.assertEqual(output[-1].tools_call_args, [{"x": 1}, {"y": 2}])

    async def test_argument_previews_are_scoped_and_never_change_execution(self):
        provider = object.__new__(module.ProviderOpenAICodex)
        tool = FunctionTool(name="card", description="Card", parameters={})
        shared = ToolSet(tools=[tool])
        seen = []

        def observe(token, text):
            seen.append((token, text))
            if text == "1":
                raise ValueError("preview rejected")

        scoped = provider.with_tool_argument_observer(shared, tool, observe)
        self.assertIs(scoped.get_tool("card"), tool)
        self.assertEqual(scoped.openai_schema(), shared.openai_schema())

        async def stream():
            for name in ("card", "other"):
                yield {
                    "type": "response.output_item.added",
                    "item": {"type": "function_call", "name": name, "id": name},
                }
            for name, delta in (
                ("card", '{"v":'),
                ("other", "{}"),
                ("card", "1"),
                ("card", "}"),
            ):
                yield {
                    "type": "response.function_call_arguments.delta",
                    "item_id": name,
                    "delta": delta,
                }
            yield SUCCESS[-1]

        for source, tools in (
            (provider, shared),
            (object.__new__(module.ProviderOpenAICodex), scoped),
            (provider, scoped),
            (provider, scoped),
        ):
            result = [item async for item in source._consume_stream(stream(), tools)]
            self.assertEqual(result[-1].tools_call_args, [{"v": 1}, {}])
        self.assertEqual([text for _, text in seen], ['{"v":', "1"] * 2)
        self.assertIs(seen[0][0], seen[1][0])
        self.assertIsNot(seen[0][0], seen[2][0])
        scoped.add_tool(FunctionTool(name="card", description="New", parameters={}))
        _ = [item async for item in provider._consume_stream(stream(), scoped)]
        self.assertEqual(len(seen), 4)
        self.assertIs(shared.get_tool("card"), tool)

    async def test_unsupported_parameters_are_not_sent(self):
        caller_payload = {
            "model": "test",
            "input": [],
            "temperature": 0.2,
            "top_p": 0.9,
            "max_output_tokens": 100,
            "max_tokens": 100,
            "service_tier": "priority",
        }
        legacy_extra = {"service_tier": "ultrafast", "reasoning": {"effort": "low"}}
        requests, _, error, _ = await self.run_stream(
            [SUCCESS],
            payload=caller_payload,
            service_tier="standard",
            custom_extra_body=legacy_extra,
        )
        self.assertIsNone(error)
        for key in ("temperature", "top_p", "max_output_tokens", "max_tokens"):
            self.assertNotIn(key, requests[0])
        self.assertNotIn("service_tier", requests[0])
        self.assertEqual(requests[0]["reasoning"]["effort"], "high")
        self.assertEqual(caller_payload["service_tier"], "priority")
        self.assertEqual(legacy_extra["service_tier"], "ultrafast")

        for tier in ("priority", "ultrafast"):
            requests, _, _, _ = await self.run_stream(
                [SUCCESS],
                payload={"model": "test", "input": [], "service_tier": "flex"},
                service_tier=tier,
                custom_extra_body={"service_tier": "standard"},
            )
            self.assertEqual(requests[0]["service_tier"], tier)

    def test_prompt_cache_key_is_stable_per_conversation(self):
        key = codex_request.prompt_cache_key
        payload = {"model": "m", "input": [{"role": "user", "content": "hi"}]}
        self.assertEqual(key("umo:1", payload), key("umo:1", {"model": "m"}))
        self.assertNotEqual(key("umo:1", payload), key("umo:2", payload))
        self.assertNotIn("umo", key("umo:1", payload))
        start = [
            {"role": "developer", "content": "rules"},
            {"role": "user", "content": "first"},
        ]
        later = {"model": "m", "input": [*start, {"role": "user", "content": "x"}]}
        self.assertEqual(key(None, {"model": "m", "input": start}), key(None, later))
        self.assertIsNone(key(None, {"model": "m", "input": start[:1]}))
        self.assertRegex(
            key(None, later), r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
        )

    async def test_disabled_before_retry_prevents_another_http_request(self):
        count = 0

        def guard():
            nonlocal count
            count += 1
            if count > 1:
                raise credential_store.CredentialSourceError("Provider disabled")

        requests, output, error, _ = await self.run_stream(
            [[OVERLOAD], SUCCESS], before_attempt=guard
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(output, [])
        self.assertIsInstance(error, credential_store.CredentialSourceError)

    async def test_exhaustion_preserves_api_error(self):
        requests, output, error, delays = await self.run_stream([[OVERLOAD]], limit=3)
        self.assertEqual(len(requests), 3)
        self.assertEqual(output, [])
        self.assertIsInstance(error, APIError)
        self.assertEqual(error.body, OVERLOAD["error"])
        self.assertEqual(delays, [1, 2])

    async def test_one_attempt_disables_replay(self):
        requests, _, error, delays = await self.run_stream([[OVERLOAD]], limit=1)
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(error, APIError)
        self.assertEqual(delays, [])

    async def test_default_attempt_limit(self):
        requests, _, error, delays = await self.run_stream([[OVERLOAD]])
        self.assertEqual(len(requests), provider_module.REQUEST_RETRY_ATTEMPTS)
        self.assertIsInstance(error, APIError)
        self.assertEqual(delays, [1, 2, 4, 8])

    async def test_cancellation_does_not_retry(self):
        requests, _, error, delays = await self.run_stream([[asyncio.CancelledError()]])
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(error, asyncio.CancelledError)
        self.assertEqual(delays, [])

    async def test_no_replay_after_text_or_reasoning(self):
        for event_type in (
            "response.output_text.delta",
            "response.reasoning_summary_text.delta",
        ):
            with self.subTest(event_type=event_type):
                requests, output, error, delays = await self.run_stream(
                    [[{"type": event_type, "delta": "partial"}, OVERLOAD]]
                )
                self.assertEqual(len(requests), 1)
                self.assertEqual(len(output), 1)
                self.assertIsInstance(error, APIError)
                self.assertEqual(delays, [])

    async def test_reasoning_deltas_are_joined_without_separators(self):
        events = [
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs_1",
                "summary_index": 0,
                "delta": delta,
            }
            for delta in ("Think", "ing ", "fast")
        ]
        events.append(
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs_1",
                "summary_index": 1,
                "delta": "Then answer",
            }
        )
        requests, output, error, _ = await self.run_stream([[*events, *SUCCESS]])
        self.assertIsNone(error)
        self.assertEqual(len(requests), 1)
        self.assertEqual(output[-1].reasoning_content, "Thinking fast\nThen answer")
        self.assertEqual(output[-1].completion_text, "ok")

    async def test_specific_error_codes(self):
        for code, retryable in (
            ("server_error", True),
            ("service_unavailable", True),
            ("invalid_token", False),
            ("usage_limit_reached", False),
            ("rate_limit_exceeded", False),
            ("invalid_request_error", False),
        ):
            with self.subTest(code=code):
                requests, _, error, delays = await self.run_stream(
                    [[{"error": {"code": code, "message": "Failure"}}], SUCCESS]
                )
                self.assertEqual(len(requests), 2 if retryable else 1)
                self.assertEqual(error is None, retryable)
                self.assertEqual(bool(delays), retryable)
                if code == "invalid_token":
                    self.assertEqual(oauth.classify_codex_error(error), "credential")
                elif code == "usage_limit_reached":
                    self.assertEqual(oauth.classify_codex_error(error), "usage_limit")

    async def test_unknown_error_does_not_retry(self):
        requests, _, error, delays = await self.run_stream(
            [[{"error": {"message": "Please try again later."}}]]
        )
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(error, APIError)
        self.assertEqual(delays, [])

    async def test_creation_and_iteration_share_attempt_budget(self):
        requests, _, error, delays = await self.run_stream([503, [OVERLOAD]], limit=3)
        self.assertEqual(len(requests), 3)
        self.assertIsInstance(error, APIError)
        self.assertEqual(len(delays), 2)

    async def test_partial_tool_state_is_discarded_on_retry(self):
        partial = {
            "type": "response.output_item.added",
            "item": {
                "type": "function_call",
                "call_id": "old",
                "name": "unused",
                "arguments": "{}",
            },
        }
        requests, output, error, _ = await self.run_stream(
            [[partial, OVERLOAD], SUCCESS]
        )
        self.assertIsNone(error)
        self.assertEqual(len(requests), 2)
        self.assertEqual(output[-1].tools_call_ids, [])

    async def test_sse_error_frame_preserves_sibling_status_and_code(self):
        # Top-level 429 usage_limit_reached must classify as usage_limit.
        with self.assertRaises(oauth.StreamEventError) as caught:
            await self.run_stream(
                [
                    [
                        {
                            "type": "error",
                            "status": 429,
                            "error": {"message": "usage_limit_reached"},
                        }
                    ]
                ]
            )
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(oauth.classify_codex_error(caught.exception), "usage_limit")
        # Top-level 503 and top-level code=server_error must retry as temporary.
        for frame in (
            {"type": "error", "status": 503, "error": {"message": "Upstream down"}},
            {"type": "error", "code": "server_error", "error": {"message": "fail"}},
        ):
            with self.subTest(frame=frame):
                requests, output, error, delays = await self.run_stream(
                    [[frame], SUCCESS], limit=2
                )
                self.assertIsNone(error)
                self.assertEqual(len(requests), 2)
                self.assertEqual(delays, [1])
                self.assertEqual(output[-1].completion_text, "ok")

    async def test_no_replay_on_disconnect_before_first_delta(self):
        for error in (httpx.ReadError, httpx.RemoteProtocolError, OSError):
            with self.subTest(error=error):
                requests, output, exc, delays = await self.run_stream(
                    [[error("lost response")], SUCCESS], limit=2
                )
                self.assertIsInstance(exc, provider_module.StreamInterrupted)
                self.assertEqual((len(requests), output, delays), (1, [], []))

    async def test_non_error_hosted_frame_oserror_is_not_masked_as_stream_event_error(
        self,
    ):
        provider = object.__new__(provider_module.ProviderOpenAICodex)
        provider.provider_config = {}
        provider.default_params = ["model", "input", "store"]

        class FakeSSE(provider_module._CodexSSEStream):
            def __init__(self):
                self.response = SimpleNamespace(
                    is_closed=False, http_version="HTTP/1.1", headers=httpx.Headers()
                )
                self._frame = SimpleNamespace(
                    json=lambda: {
                        "type": "response.completed",
                        "response": {
                            "id": "r1",
                            "status": "completed",
                            "output": [{"type": "web_search_call"}],
                        },
                    }
                )

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise OSError("socket broke after hosted frame")

            async def close(self):
                pass

        with (
            patch.object(provider, "_create_sse", AsyncMock(return_value=FakeSSE())),
            self.assertRaises(provider_module.StreamInterrupted) as caught,
        ):
            async for _ in provider._query_stream(
                SimpleNamespace(default_headers={}),
                {"model": "test", "input": []},
                None,
                request_max_retries=1,
            ):
                pass
        self.assertNotIsInstance(caught.exception, oauth.StreamEventError)

    async def test_content_part_done_null_indices_and_hosted_followup(
        self,
    ):
        provider = object.__new__(provider_module.ProviderOpenAICodex)
        provider.provider_config = {}
        provider.default_params = ["model", "input", "store"]

        async def null_index_stream():
            yield {
                "type": "response.content_part.done",
                "output_index": None,
                "content_index": None,
                "part": {"type": "output_text", "text": "hello", "annotations": []},
            }
            yield {
                "type": "response.output_text.delta",
                "output_index": None,
                "delta": "hello",
            }
            yield {
                "type": "response.completed",
                "response": {"id": "r1", "status": "completed", "output": []},
            }

        items = [
            item async for item in provider._consume_stream(null_index_stream(), None)
        ]
        self.assertEqual(items[-1].completion_text, "hello")

        # A new hosted action makes even an empty image follow-up unsafe to replay.
        hosted_empty = [
            {"type": "response.output_item.added", "item": {"type": "web_search_call"}},
            {
                "type": "response.completed",
                "response": {"id": "r2", "status": "completed", "output": []},
            },
        ]
        image_input_payload = {
            "model": "test",
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "img1",
                    "output": "continue",
                }
            ],
        }
        with patch.object(
            provider_module.image_generation, "delivered_image_only", return_value=False
        ):
            requests, _, error, _ = await self.run_stream(
                [hosted_empty], payload=image_input_payload, limit=2
            )
        self.assertIsInstance(error, provider_module.StreamInterrupted)
        self.assertEqual(len(requests), 1)

    async def test_streaming_concatenation_and_payload_isolation(self):
        caller_input = [{"role": "user", "content": "hi"}]
        caller_tools = [{"type": "function", "name": "alpha", "parameters": {}}]
        caller_reasoning = {"effort": "low"}
        caller_include = ["custom"]
        caller_payload = {
            "model": "gpt-6.2-sol",
            "instructions": "be concise",
            "input": caller_input,
            "tools": caller_tools,
            "reasoning": caller_reasoning,
            "include": caller_include,
        }
        many_deltas = [
            {"type": "response.output_text.delta", "delta": f"chunk-{i}|"}
            for i in range(64)
        ]
        many_deltas.append(
            {
                "type": "response.completed",
                "response": {"id": "r_big", "status": "completed", "output": []},
            }
        )
        requests, output, error, _ = await self.run_stream(
            [[OVERLOAD], many_deltas], payload=caller_payload, limit=2
        )
        self.assertIsNone(error)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(
            output[-1].completion_text, "".join(f"chunk-{i}|" for i in range(64))
        )
        # Caller structures must remain completely unmutated across shaping & retry.
        self.assertEqual(caller_payload["instructions"], "be concise")
        self.assertEqual(caller_input, [{"role": "user", "content": "hi"}])
        self.assertEqual(
            caller_tools, [{"type": "function", "name": "alpha", "parameters": {}}]
        )
        self.assertEqual(caller_reasoning, {"effort": "low"})
        self.assertEqual(caller_include, ["custom"])

    async def test_image_resize_cache_isolation_budget_ttl_and_clear(self):
        from base64 import b64encode
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (2200, 100), color="red").save(buf, format="JPEG")
        large_url = "data:image/jpeg;base64," + b64encode(buf.getvalue()).decode(
            "ascii"
        )
        small_buf = BytesIO()
        Image.new("RGB", (64, 64), color="blue").save(small_buf, format="PNG")
        small_url = "data:image/png;base64," + b64encode(small_buf.getvalue()).decode(
            "ascii"
        )

        image_input = provider_module.image_input
        cache = image_input.ImageResizeCache(
            max_bytes=512 * 1024, max_entries=8, ttl_seconds=60.0
        )
        calls = 0
        real_resize = image_input._resize_data_url

        def counting_resize(url, limit):
            nonlocal calls
            calls += 1
            return real_resize(url, limit)

        def make_items(url):
            return [
                {
                    "type": "message",
                    "content": [{"type": "input_image", "image_url": url}],
                }
            ]

        with patch.object(image_input, "_resize_data_url", side_effect=counting_resize):
            # Same session scope reuses cached resized image without re-decoding.
            first = make_items(large_url)
            second = make_items(large_url)
            await image_input.resize_input_images(first, cache=cache, scope=b"sess-a")
            await image_input.resize_input_images(second, cache=cache, scope=b"sess-a")
            self.assertEqual(calls, 1)
            self.assertEqual(
                first[0]["content"][0]["image_url"],
                second[0]["content"][0]["image_url"],
            )
            # Different session scope is strictly isolated.
            other = make_items(large_url)
            await image_input.resize_input_images(other, cache=cache, scope=b"sess-b")
            self.assertEqual(calls, 2)
            # Unscoped calls never persist across calls.
            unscoped = make_items(large_url)
            await image_input.resize_input_images(unscoped, cache=cache, scope=None)
            self.assertEqual(calls, 3)
            # Small unchanged images consume 0 retained bytes and still hit cache.
            before_bytes = cache._total_bytes
            await image_input.resize_input_images(
                make_items(small_url), cache=cache, scope=b"sess-a"
            )
            await image_input.resize_input_images(
                make_items(small_url), cache=cache, scope=b"sess-a"
            )
            self.assertEqual(calls, 4)
            self.assertEqual(cache._total_bytes, before_bytes)
            # TTL expiration evicts entries.
            short = image_input.ImageResizeCache(ttl_seconds=0.0)
            await image_input.resize_input_images(
                make_items(large_url), cache=short, scope=b"sess-a"
            )
            await image_input.resize_input_images(
                make_items(large_url), cache=short, scope=b"sess-a"
            )
            self.assertEqual(calls, 6)
            # clear() drops all retained bytes.
            cache.clear()
            self.assertEqual(cache._total_bytes, 0)
            self.assertEqual(len(cache._entries), 0)


if __name__ == "__main__":
    unittest.main()
