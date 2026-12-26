"""Exercise actual SDK, socket reader and AstrBot tool clocks against loopback only."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import patch

from run import LAB


async def probe(quiet, timeout):
    import httpx
    from aiohttp import web
    from astrbot.core.agent.tool import FunctionTool
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
    from openai import AsyncOpenAI

    from src import codex_socket as ws
    from src.provider import ProviderOpenAICodex

    created = {"type": "response.created", "response": {"id": "synthetic"}}
    progress = {"type": "response.in_progress", "response": {"id": "synthetic"}}
    completed = {
        "type": "response.completed",
        "response": {"id": "synthetic", "status": "completed", "output": []},
    }

    async def endpoint(req):
        socket = req.method == "GET"
        pump = None
        if socket:
            reply = web.WebSocketResponse()
            await reply.prepare(req)
            await reply.receive_json()
            # aiohttp's automatic PONG requires an active reader. Leave one
            # negative control with an entirely unresponsive WS peer.
            if not req.headers.get("ignore-ping"):
                pump = asyncio.create_task(reply.receive())
        else:
            await req.read()
            reply = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await reply.prepare(req)

        async def emit(data):
            if socket:
                await reply.send_json(data)
            else:
                await reply.write(("data: " + json.dumps(data) + "\n\n").encode())

        try:
            await emit(created)
            if req.headers.get("prime"):
                pass
            elif req.headers.get("tick"):
                await asyncio.sleep(quiet / 2)
                await emit(progress)
                await asyncio.sleep(quiet / 2)
            else:
                await asyncio.sleep(quiet)
            await emit(completed)
            if socket:
                await reply.close()
            else:
                await reply.write_eof()
        except ConnectionError:
            pass
        finally:
            if pump:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
        return reply

    app = web.Application()
    app.router.add_route("*", "/responses", endpoint)
    server = web.AppRunner(app, access_log=None)
    await server.setup()
    await web.TCPSite(server, "127.0.0.1", 0).start()
    base = f"127.0.0.1:{server.addresses[0][1]}"

    async def sdk(seconds, tick, prime=False, *, fast=False):
        async with AsyncOpenAI(
            api_key="synthetic",
            base_url="http://" + base,
            max_retries=0,
            timeout=seconds,
            http_client=httpx.AsyncClient(trust_env=False),
        ) as client:
            headers = {"prime": "1"} if prime else ({"tick": "yes"} if tick else {})
            body = {"model": "synthetic", "input": "test", "stream": True}
            stream = (
                await ProviderOpenAICodex._create_sse(client, body, headers)
                if fast
                else await client.responses.create(**body, extra_headers=headers)
            )
            async with stream:
                async for event in stream:
                    yield event["type"] if fast else event.type

    async def json_sse(seconds, tick):
        async with aclosing(sdk(seconds, tick, fast=True)) as source:
            async for event in source:
                yield event

    async def socket(seconds, tick, *, pong=True):
        pool = ws.SocketPool()
        pool.bind("test", b"owner")
        route = ws.SocketRoute(
            "test",
            b"owner",
            None,
            ({"tick": "yes"} if tick else {}) if pong else {"ignore-ping": "yes"},
            None,
            seconds,
            False,
            False,
        )
        try:
            async with pool.stream(route, {"model": "synthetic"}) as stream:
                async for event in stream:
                    yield event["type"]
        finally:
            await pool.close()

    async def missing_pong(seconds, tick):
        async with aclosing(socket(seconds, tick, pong=False)) as source:
            async for event in source:
                yield event

    async def handler(event):
        await asyncio.sleep(quiet)
        return "completed"

    async def tool(seconds, tick):
        run = SimpleNamespace(
            context=SimpleNamespace(event=object()), tool_call_timeout=seconds
        )
        test = FunctionTool(
            name="quiet_fixture", parameters={}, description="test", handler=handler
        )
        async with aclosing(FunctionToolExecutor._execute_local(test, run)) as source:
            async for _ in source:
                yield "tool.completed"

    async def one(fn, seconds, tick):
        start = time.monotonic()
        events = []
        result = "ended_early"
        try:
            async with aclosing(fn(seconds, tick)) as stream:
                async for kind in stream:
                    events.append([round(time.monotonic() - start, 4), kind])
                    if kind in ("response.completed", "tool.completed"):
                        result = "completed"
        except Exception as exc:  # noqa: BLE001 - report types only
            result = (
                "tool_timeout"
                if "execution timeout" in str(exc)
                else type(exc).__name__
            )
        return {
            "path": fn.__name__,
            "quiet_s": quiet,
            "limit_s": seconds,
            "tick": tick,
            "events": events,
            "elapsed_s": round(time.monotonic() - start, 4),
            "outcome": result,
        }

    try:
        with patch.object(ws, "_URL", "ws://" + base + "/responses"):
            # Import lazy SDK event models before starting the timing probes.
            async for _ in sdk(10, False, prime=True):
                pass
            return await asyncio.gather(
                one(missing_pong, quiet + 5, False),
                *(
                    one(fn, seconds, tick)
                    for fn in (sdk, json_sse, socket, tool)
                    for seconds, tick in [
                        (timeout, False),
                        (quiet + 5, False),
                        (timeout, True),
                    ]
                    if fn != tool or not tick
                ),
            )
    finally:
        await server.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--short", action="store_true")
    options = parser.parse_args()
    os.umask(0o077)
    LAB.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(dir=LAB) as temp:
        os.environ.update(ASTRBOT_ROOT=temp, CODEX_HOME=temp)
        os.chdir(temp)
        os.makedirs("data/plugins")
        data = asyncio.run(probe(1.65, 1) if options.short else probe(123, 120))
        print(json.dumps(data, indent=2))
