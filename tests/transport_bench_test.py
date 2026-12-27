"""Exercise the instrumented SDK paths on real loopback HTTP/1.1 sockets."""

from __future__ import annotations

import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests" / "transport_bench"), str(ROOT)]

import httpx
from aiohttp import web
from metrics import Trace, clock, current, instrument
from openai import AsyncOpenAI
from openai.types.responses import ResponseTextDeltaEvent
from sdk_control import typed_events

from src import provider as adapter


class TransportBenchTests(unittest.IsolatedAsyncioTestCase):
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
            times = [
                row[k + "_ms"]
                for k in (
                    "sent",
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


if __name__ == "__main__":
    unittest.main()
