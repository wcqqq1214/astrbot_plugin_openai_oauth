"""Optional local view bridge. Only checked, synthetic UI data reaches the renderer."""

import asyncio
import json
import math
import time
from pathlib import Path

from aiohttp import ClientError, web

FIELDS = {
    "text_visible_ms",
    "sentence_visible_ms",
    "card_visible_ms",
    "ink_ms",
    "ink_group_ms",
    "last_mark_ms",
    "settled_ms",
    "end_ms",
    "max_marks",
    "updates",
    "scene",
    "hidden",
    "render_error",
}


class Renderer:
    def __init__(self, port, view):
        self.port = port
        self.view = view
        self.queue = None
        self.connection = None
        self.runner = None
        self.attached = asyncio.Event()

    async def open(self):
        app = web.Application()

        async def page(request):
            return web.FileResponse(Path(__file__).with_suffix(".html"))

        async def view(request):
            return web.Response(body=self.view, content_type="text/html")

        app.add_routes(
            [
                web.get("/", page),
                web.get("/view", view),
                web.get("/measure", self.listen),
            ]
        )
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
        print(f"View bridge ready at http://127.0.0.1:{self.port}/", flush=True)

    async def listen(self, request):
        if (
            self.connection is not None
            or request.headers.get("Origin") != f"http://127.0.0.1:{self.port}"
        ):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=2048)
        self.connection = ws
        incoming = self.incoming = asyncio.Queue(maxsize=4)
        try:
            await ws.prepare(request)
            self.attached.set()
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    if incoming.full():
                        break
                    incoming.put_nowait(msg.data)
        finally:
            if not incoming.full():
                incoming.put_nowait(None)
            self.connection = None
            self.attached.clear()
        return ws

    async def prepare(self, row):
        if self.runner is None:
            await self.open()
        if not self.attached.is_set():
            print("Waiting for a local view before dispatch.", flush=True)
        await asyncio.wait_for(self.attached.wait(), timeout=240)
        socket = self.connection
        self.replies = self.incoming
        label = f"{row['model']} · {row['case']:02d} / {row['arm']} · {row['rep'] + 1}"
        start = time.perf_counter()
        await socket.send_json({"op": "reset", "label": label})
        if await asyncio.wait_for(self.replies.get(), timeout=10) != "ready":
            raise ValueError("Renderer out of sync")
        row["bridge_rtt_ms"] = round((time.perf_counter() - start) * 1000, 3)
        self.queue = asyncio.Queue()
        self.task = asyncio.create_task(self.send(socket))

    def emit(self, op, value=None):
        self.queue.put_nowait({"op": op, "value": value})

    async def send(self, socket):
        while True:
            msg = await self.queue.get()
            await socket.send_json(msg)
            if msg["op"] == "finish":
                return

    async def finish(self):
        self.emit("finish")
        try:
            async with asyncio.timeout(10):
                await self.task
                reply = await self.replies.get()
                data = json.loads(reply) if reply else None
        except (ClientError, OSError, ValueError, RuntimeError):
            data = None
        if not isinstance(data, dict):
            # Keep upstream data even if the local browser exited mid-turn.
            # Do not repeat a completed generation to repair a missing timestamp.
            print("Renderer unavailable. Preserving upstream results.", flush=True)
            return {"render_error": True}
        return {
            k: v
            for k, v in data.items()
            if k in FIELDS
            and isinstance(v, (int, float))
            and math.isfinite(v)
            and 0 <= v <= 600000
        }

    async def close(self):
        if self.connection is not None:
            await self.connection.close()
        if self.runner is not None:
            await self.runner.cleanup()
