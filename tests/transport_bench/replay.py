"""Loopback burst and paced stream controls, with and without benchmark tracing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import tempfile
import time
from contextlib import ExitStack, aclosing
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

from run import LAB


async def run():
    import aiohttp
    import httpx
    from aiohttp import web
    from astrbot.core import db_helper
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from httpcore._backends.anyio import AnyIOStream
    from metrics import Trace, clock, current, instrument
    from openai import AsyncOpenAI
    from sdk_control import SSE_CONTROL_VERSION, typed_events

    from src import codex_socket as ws
    from src import provider as adapter

    if writer := getattr(db_helper, "chat_usage_writer", None):
        await writer.close()
    mark = {}
    case = {}
    rows = []
    request = {"model": "test", "input": [{"role": "user", "content": "fixture"}]}
    response_ids = count(1)
    added = json.dumps(
        {
            "type": "response.output_item.added",
            "item": {
                "type": "function_call",
                "id": "item",
                "name": "card",
                "call_id": "test",
                "arguments": "",
            },
        }
    )

    async def endpoint(req):
        socket = req.method == "GET"
        if socket:
            out = web.WebSocketResponse()
            await out.prepare(req)
        else:
            out = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await req.read()
            await out.prepare(req)

        async def send(events):
            if socket:
                for event in events:
                    await out.send_str(event)
            else:
                await out.write("".join("data: " + x + "\n\n" for x in events).encode())

        async def emit():
            await send([case["created"], added] if case["args"] else [case["created"]])
            await asyncio.sleep(0.02)
            for index, batch in enumerate(case["batches"]):
                if index:
                    await asyncio.sleep(0.1)
                mark.setdefault("server_first", clock())
                await send(batch)
            mark["server_terminal"] = clock()
            await send([case["completed"]])

        if socket:
            async for msg in out:
                if msg.type == web.WSMsgType.TEXT:
                    await emit()
        else:
            await emit()
            await out.write(b"data: [DONE]\n\n")
            await out.write_eof()
        return out

    app = web.Application()
    app.router.add_route("*", "/responses", endpoint)
    server = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
    await server.setup()
    await web.TCPSite(server, "127.0.0.1", 0).start()
    base = f"127.0.0.1:{server.addresses[0][1]}"
    from src.credential_store import CredentialSnapshot

    login = CredentialSnapshot(
        refresh_token="",
        expires=None,
        cooldown_until=None,
        cooldown_reason=None,
        account_id="test",
        access_token="test",
        source_id="test",
        credential_origin="test",
    )
    provider = adapter.ProviderOpenAICodex(
        {"id": "test", "model": "test", "key": ""}, {}
    )
    raw = provider._create_sse
    tool = FunctionTool(name="card", description="fixture", parameters={})

    def callback(delta):
        mark.setdefault("first_callback", clock())
        mark["last_callback"] = clock()
        mark["count"] = mark.get("count", 0) + 1
        if trace := current.get():
            trace.callback("args" if case["args"] else "text", delta)

    tools = provider.with_tool_argument_observer(
        ToolSet(tools=[tool]), tool, lambda _, delta: callback(delta)
    )
    handler = aiohttp.client_proto.ResponseHandler

    def record(data):
        if b".delta" in data:
            mark.setdefault("first_read", clock())

    def ws_read(self, data):
        record(data)
        return case["on_ws"](self, data)

    async def http_read(self, *args, **kwargs):
        data = await case["on_http"](self, *args, **kwargs)
        record(data)
        return data

    async def one(client, mode, traced, args, paced, rep):
        mark.clear()
        count = 64 if paced else 512
        fragments = ["x"] * count
        if args:
            fragments[0] = '{"v":"'
            fragments[-1] = '"}'
        events = [
            json.dumps(
                {
                    "type": "response.function_call_arguments.delta"
                    if args
                    else "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "item_id": "item",
                    "delta": value,
                    "sequence_number": i + 2,
                }
            )
            for i, value in enumerate(fragments)
        ]
        batch = 16 if paced else count
        rid = f"test-{next(response_ids)}"
        response = {"id": rid, "model": "test", "status": "completed", "output": []}
        case.update(
            created=json.dumps({"type": "response.created", "response": {"id": rid}}),
            completed=json.dumps({"type": "response.completed", "response": response}),
            mode="http_sse" if mode == "json_sse" else mode,
            args=args,
            batches=[events[i : i + batch] for i in range(0, count, batch)],
        )
        with ExitStack() as s:
            if mode == "http_sse":
                typed_events(provider)
            else:
                provider._create_sse = raw
            if traced:
                instrument(s)
                t = Trace("fixture", clock())
                token = current.set(t)
                s.callback(current.reset, token)
            # Timestamp equivalent reads on both paths before the full probe.
            case.update(on_ws=handler.data_received, on_http=AnyIOStream.read)
            s.enter_context(patch.object(handler, "data_received", ws_read))
            s.enter_context(patch.object(AnyIOStream, "read", http_read))
            cpu = time.process_time()
            async with aclosing(
                provider._query_stream(
                    client,
                    request,
                    tools if args else None,
                    request_max_retries=1,
                    snapshot=login,
                    session_scope=b"test",
                )
            ) as responses:
                async for r in responses:
                    if r.is_chunk and r.completion_text:
                        callback(r.completion_text)
            if mark.get("count") != count:
                raise ValueError("Unexpected callback count")
            if traced and not t.row["network_reads"]:
                raise ValueError("Trace missed the upstream stream")

        def ms(a, b):
            return round((mark[b] - mark[a]) * 1000, 3)

        return {
            "transport": mode,
            "sse_control_version": SSE_CONTROL_VERSION if mode != "websocket" else None,
            "traced": traced,
            "kind": "args" if args else "text",
            "paced": paced,
            "rep": rep,
            "count": count,
            "cpu_ms": round((time.process_time() - cpu) * 1000, 3),
            "read_to_callback_ms": ms("first_read", "first_callback"),
            "send_to_callback_ms": ms("server_first", "first_callback"),
            "callback_span_ms": ms("first_callback", "last_callback"),
            "before_terminal": mark["first_callback"] < mark["server_terminal"],
            "delivery_span_ms": ms("server_first", "server_terminal"),
        }

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        base_url="http://" + base,
        http_client=httpx.AsyncClient(trust_env=False),
    ) as client:
        with (
            patch.object(ws, "_URL", "ws://" + base + "/responses"),
            patch.object(ws, "proxy_bypass", return_value=True),
            patch.object(
                adapter.runtime, "transport_settings", lambda: (case["mode"], False)
            ),
            patch.object(
                adapter.runtime, "native_web_search_enabled", return_value=False
            ),
            patch.object(
                adapter.runtime,
                "get_coordinator",
                return_value=SimpleNamespace(source_settings=lambda *_: {"proxy": ""}),
            ),
        ):
            try:
                for mode in ("http_sse", "json_sse", "websocket"):
                    for args in (True, False):
                        await one(client, mode, False, args, False, -1)
                tests = [
                    (mode, traced, args, paced, r)
                    for mode in ("http_sse", "json_sse", "websocket")
                    for traced in (False, True)
                    for args in (True, False)
                    for paced in (False, True)
                    for r in range(3 if paced else 6)
                ]
                random.Random(261227).shuffle(tests)
                for test in tests:
                    rows.append(await one(client, *test))
            finally:
                await provider.terminate()
                await server.cleanup()
    return rows


if __name__ == "__main__":
    os.umask(0o077)
    LAB.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(dir=LAB) as temp:
        os.environ.update(ASTRBOT_ROOT=temp, CODEX_HOME=temp)
        os.chdir(temp)
        os.makedirs("data/plugins")
        print(json.dumps(asyncio.run(run()), indent=2))
