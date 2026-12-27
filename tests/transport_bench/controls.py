"""Opt-in transport controls. Run separately from the A–G measurements."""

from __future__ import annotations

import argparse
import asyncio
import base64
import importlib
import io
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from unittest.mock import patch

from run import (
    LAB,
    MODELS,
    Account,
    Guard,
    PinnedSource,
    append,
    provider_for,
    request,
)


def image_question():
    from PIL import Image
    from scenarios import Work

    rng = random.Random(261227)
    picture = Image.frombytes("RGB", (384, 256), rng.randbytes(384 * 256 * 3))
    picture.paste((255, 0, 0), (0, 0, 384, 64))
    buffer = io.BytesIO()
    picture.save(buffer, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    return Work(
        "image",
        None,
        contexts=[
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": uri}},
                    {"type": "text", "text": "这张图顶部横条是什么颜色？只给出颜色。"},
                ],
            }
        ],
    )


@contextmanager
def compression(arm):
    import aiohttp
    import httpx
    from metrics import clock, current

    send = httpx.AsyncClient._send_single_request
    connect = aiohttp.ClientSession.ws_connect
    transport = asyncio.sslproto._SSLProtocolTransport
    write = transport.write

    async def http(self, req):
        t = current.get()
        if t and req.url.path.endswith("/responses"):
            if arm == "Z":
                start = clock()
                payload = (
                    await asyncio.to_thread(
                        subprocess.run,
                        ["zstd", "-q", "-3", "-c"],
                        input=req.content,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        check=True,
                    )
                ).stdout
                t.row["compress_cli_ms"] = round((clock() - start) * 1000, 3)
                headers = req.headers.copy()
                headers["content-length"] = str(len(payload))
                headers["content-encoding"] = "zstd"
                req = httpx.Request(
                    req.method,
                    req.url,
                    headers=headers,
                    content=payload,
                    extensions=req.extensions,
                )
            t.row["payload_bytes"] = len(req.content)
        return await send(self, req)

    def socket(*args, **kwargs):
        if arm == "W":
            kwargs["compress"] = 15
        return connect(*args, **kwargs)

    def count(self, data):
        t = current.get()
        if (
            t
            and t.row.get("protocol") == "WS"
            and "send_start_ms" in t.row
            and "sent_ms" not in t.row
        ):
            t.row["frame_bytes"] = t.row.get("frame_bytes", 0) + len(data)
        return write(self, data)

    with (
        patch.object(httpx.AsyncClient, "_send_single_request", http),
        patch.object(aiohttp.ClientSession, "ws_connect", socket),
        patch.object(transport, "write", count),
    ):
        yield


async def generate(provider, account, model, session, zero, prime, variant):
    from metrics import Trace, current, protocols, watching
    from scenarios import short

    from src import codex_request
    from src import codex_socket as socket
    from src import provider as adapter

    key = codex_request.prompt_cache_key(session, {"model": model})
    snap = account.ensure_inference_available("local")
    body = {
        "model": model,
        "input": [{"type": "message", "role": "user", "content": short(variant)}],
        "store": False,
        "stream": True,
        "reasoning": {"effort": "high"},
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": key,
    }
    async with provider._source_client(snap) as client:
        route = socket.SocketRoute.create(
            source="local",
            owner=adapter._owner(snap, ""),
            session=adapter._session_scope(session, session),
            model=model,
            headers={**client.default_headers, **codex_request.session_headers(key)},
            proxy="",
            timeout=120,
            token=snap.access_token,
            auto=False,
            incremental=False,
        )
        conn = None
        rows = []
        parent = None
        try:
            for prepare in [True, False] if prime else [False]:
                account.ensure_inference_available("local")
                trace = Trace("prepare" if prepare else "generate", zero)
                trace.logical = body
                marker = current.set(trace)
                trace.row["reused"] = conn is not None
                try:
                    if conn is None:
                        conn = await provider._socket_pool._connect(route)
                    wire = dict(body)
                    if prepare:
                        wire["generate"] = False
                    if parent:
                        wire.update(input=[], previous_response_id=parent)
                    await conn.ws.send_str(socket._encode(wire))
                    stream = socket.SocketStream(conn, route, body, parent)
                    async for event in stream:
                        if event["type"] in (
                            "error",
                            "response.failed",
                            "response.incomplete",
                        ):
                            raise Guard("preparation_or_generation_rejected")
                    if not (
                        stream.completed
                        and trace.row.get("model_ack") == model
                        and trace.row.get("high_ack")
                    ):
                        raise Guard("invalid_generation")
                    trace.row["success"] = True
                    rows.append(trace.finish())
                    if prepare:
                        if trace.row.get("output_tokens") != 0:
                            raise Guard("unexpected_output_during_prewarm")
                        parent = stream.response_id
                finally:
                    if conn:
                        watching.pop(id(conn.ws), None)
                    protocols.pop(trace.protocol, None)
                    current.reset(marker)
        finally:
            if conn:
                await conn.close()
        return rows


async def run(args, dest):
    from astrbot.core import db_helper
    from metrics import clock, instrument
    from scenarios import work

    from src import provider as candidate

    if writer := getattr(db_helper, "chat_usage_writer", None):
        await writer.close()
    sys.meta_path.insert(0, PinnedSource())
    baseline = importlib.import_module("bench_base.provider")
    account = Account(args.reserve_percent)
    await account.check()
    count = 0
    rng = random.Random(261227)
    with ExitStack() as stack:
        instrument(stack)
        for case in map(int, args.cases.split(",")):
            arms = list({15: "AKLB", 16: "HZEW", 17: "HZEW", 18: "NP"}[case])
            for name in args.models.split(","):
                model = MODELS[name]
                session = "synthetic-" + str(uuid.uuid4())
                for rep in range(args.runs):
                    rng.shuffle(arms)
                    for order, arm in enumerate(arms):
                        size = 3 if case == 15 else 2 if arm == "P" else 1
                        if count + size > args.limit:
                            raise Guard("request_limit")
                        if count and count // 6 != (count + size) // 6:
                            await account.check()
                        mod = baseline if arm in ("A", "K") else candidate
                        impl = {
                            "K": "A",
                            "L": "B",
                            "Z": "H",
                            "W": "E",
                            "P": "E",
                            "N": "E",
                        }.get(arm, arm)
                        provider = provider_for(mod, model, account, impl)
                        if arm in ("K", "L"):
                            other = candidate if arm == "K" else baseline
                            provider._create_http_client = (
                                other.ProviderOpenAICodex._create_http_client.__get__(
                                    provider
                                )
                            )
                        try:
                            steps = []
                            if case == 15:
                                steps = [work(1, variant)[0] for variant in range(3)]
                                for label, step in zip(
                                    ("first", "next", "idle"), steps
                                ):
                                    step.name = label
                            if case in (16, 17):
                                steps = [
                                    work(3, rep)[0] if case == 16 else image_question()
                                ]
                            zero = clock()
                            cpu = time.process_time()
                            rows = []
                            if case == 18:
                                rows = await generate(
                                    provider,
                                    account,
                                    model,
                                    session,
                                    zero,
                                    arm == "P",
                                    rep,
                                )
                            for step in steps:
                                if step.name == "idle":
                                    await asyncio.sleep(6.25)
                                with (
                                    compression(arm)
                                    if case in (16, 17)
                                    else nullcontext()
                                ):
                                    result, answer = await request(
                                        provider, session, step, zero
                                    )
                                if case == 17 and answer:
                                    result["image_correct"] = "红" in (
                                        answer.completion_text or ""
                                    )
                                rows.append(result)
                                if not result["success"]:
                                    break
                            append(
                                dest,
                                {
                                    "model": model,
                                    "arm": arm,
                                    "rep": rep,
                                    "case": case,
                                    "order": order,
                                    "block": 0,
                                    "seed": 261227,
                                    "client_version": mod.oauth.codex_client_version(),
                                    "elapsed_ms": round((clock() - zero) * 1000, 3),
                                    "cpu_ms": round(
                                        (time.process_time() - cpu) * 1000, 3
                                    ),
                                    "ok": all(r["success"] for r in rows),
                                    "requests": rows,
                                },
                            )
                            count += len(rows)
                        finally:
                            await provider.terminate()
    await account.check()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--cases", default="15,16,17,18")
    parser.add_argument("--models", default="astra")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--reserve-percent", type=int, default=15)
    parser.add_argument("--limit", type=int, default=23)
    parser.add_argument("--label", required=True)
    options = parser.parse_args()
    if not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_-]*", options.label):
        raise SystemExit("Invalid label.")
    os.umask(0o077)
    LAB.mkdir(parents=True, exist_ok=True)
    dest = LAB / (options.label + ".jsonl")
    if dest.exists():
        raise SystemExit("Choose a fresh label.")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(dir=LAB) as temp:
        os.environ.update(ASTRBOT_ROOT=temp)
        os.chdir(temp)
        os.makedirs("data/plugins")
        try:
            asyncio.run(run(options, dest))
        except Guard as exc:
            raise SystemExit(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - exclude all raw exceptions from logs
            import traceback

            for frame in traceback.extract_tb(exc.__traceback__):
                print(os.path.basename(frame.filename), frame.name, frame.lineno)
            raise SystemExit(type(exc).__name__) from None
