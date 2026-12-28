"""Read-only timing probes installed in an isolated benchmark process."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re
import statistics
import time
from collections import Counter, deque
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from unittest.mock import patch
from weakref import WeakKeyDictionary, WeakSet

import aiohttp
import httpx
import psutil
from httpcore._async.connection_pool import AsyncPoolRequest
from httpcore._async.http11 import AsyncHTTP11Connection
from httpcore._async.http_proxy import AsyncTunnelHTTPConnection
from httpcore._backends.anyio import AnyIOStream
from openai import AsyncStream
from sdk_control import SSE_CONTROL_VERSION
from stages import add_stages

from src import codex_socket

clock = time.perf_counter
current = ContextVar("trace", default=None)
watching = {}
prewarmed = WeakSet()
protocols = {}
KINDS = {
    "response.created": "created",
    "response.in_progress": "progress",
    "response.reasoning_text.delta": "reasoning",
    "response.reasoning_summary_text.delta": "reasoning",
    "response.reasoning.delta": "reasoning",
    "response.reasoning_summary.delta": "reasoning",
    "response.custom_tool_call_input.delta": "custom_input",
    "response.output_text.delta": "text",
    "response.refusal.delta": "refusal",
    "response.function_call_arguments.delta": "args",
    "response.function_call_arguments.done": "args_done",
    "response.output_item.done": "item_done",
    "response.output_item.added": "item",
    "response.completed": "completed",
    "response.failed": "failed",
    "response.incomplete": "incomplete",
    "response.metadata": "metadata",
    "codex.response.metadata": "codex_meta",
    "codex.rate_limits": "quota",
    "responsesapi.websocket_timing": "server",
    "error": "error",
}
BODIES = {"text", "args"}
CONTENT = BODIES | {"reasoning", "refusal", "custom_input"}


def get(obj, name, default=None):
    return (
        obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
    )


def fingerprint(body):
    encoded = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def quantile(samples, q):
    if not samples:
        return None
    if len(samples) == 1:
        return samples[0]
    if q == 50:
        return statistics.median(samples)
    return statistics.quantiles(samples, n=100, method="inclusive")[q - 1]


class LoopProbe:
    """Measure local timer lateness independently of network or response events."""

    def __init__(self, zero):
        self.start = zero
        self.samples = []
        self.schedule()

    def schedule(self):
        loop = asyncio.get_running_loop()
        self.deadline = loop.time() + 0.1
        self.handle = loop.call_at(self.deadline, self.tick)

    def tick(self):
        now = asyncio.get_running_loop().time()
        self.samples.append((max(0, now - self.deadline), clock() - self.start))
        self.schedule()

    def finish(self, row):
        self.handle.cancel()
        if self.samples:
            peak, peak_at = max(self.samples)
            row["loop_lag_peak_ms"] = round(1000 * peak, 3)
            row["loop_lag_at_ms"] = round(1000 * peak_at, 3)
            row["loop_lag_p90_ms"] = round(
                1000 * quantile([n for n, _ in self.samples], 90), 3
            )


class Trace:
    def __init__(self, part, zero):
        self.start = clock()
        self.row = {
            "part": part,
            "utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "offset_ms": round((self.start - zero) * 1000, 3),
            "events": [],
            "success": False,
            "dispatches": 0,
            "sends": 0,
            "fallbacks": 0,
        }
        self.last_read = None
        self.last_raw = None
        self.last_decoded = None
        self.response = None
        self.http_response = None
        self.sentences = False
        self.meaningful = []
        self._started = {}
        self._http = {}
        self._tunnel = False
        self._ws_tls = None
        self._raw = 0
        self.wire_ms = None
        self.protocol = None
        self._ws_id = None
        self.frames = deque()
        self.buffer = bytearray()
        self.row["network_reads"] = []

    def _reset_stream_state(self):
        row = self.row
        row["events"] = []
        row["network_reads"] = []
        for key in (
            "first_event_ms",
            "first_content_ms",
            "first_item_ms",
            "first_item_network_ms",
            "first_reasoning_item_ms",
            "first_tool_ms",
            "created_ms",
            "created_network_ms",
            "model_ack",
            "high_ack",
            "parent_ack",
            "server_ms",
            "useful_ms",
            "useful_network_ms",
            "useful_read_ms",
            "useful_raw_ms",
            "last_useful_ms",
            "network_to_decode_ms",
            "read_to_decode_ms",
            "raw_to_decode_ms",
            "args_done_ms",
            "args_done_network_ms",
            "terminal",
            "terminal_ms",
            "terminal_network_ms",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "reasoning_tokens",
            "total_tokens",
            "first_frame_ms",
            "first_read_ms",
            "first_raw_ms",
            "unmatched_frames",
        ):
            row.pop(key, None)
        for kind in CONTENT:
            for key in (
                f"first_{kind}_ms",
                f"last_{kind}_ms",
                f"first_{kind}_network_ms",
                f"last_{kind}_network_ms",
                f"{kind}_network_to_decode_ms",
            ):
                row.pop(key, None)
        self._raw = 0
        self.meaningful.clear()
        self.response = None
        self.last_read = self.last_raw = self.last_decoded = self.wire_ms = None
        self.frames.clear()
        self.buffer.clear()

    def opened(self, headers):
        proc = psutil.Process()
        limit = headers.get("x-codex-websocket-max-message-bytes", "")
        if limit.isascii() and limit.isdecimal() and len(limit) <= 12:
            self.row["ws_message_limit_bytes"] = int(limit)
        self.row.update(
            has_turn_state="x-codex-turn-state" in headers,
            has_ws_limit="x-codex-websocket-max-message-bytes" in headers,
            encoded=bool(headers.get("content-encoding")),
            fds_open=proc.num_fds(),
            rss_open=proc.memory_info().rss,
        )

    def now(self):
        return round((clock() - self.start) * 1000, 3)

    def add(self, name, ms):
        self.row[name] = round(self.row.get(name, 0) + ms, 3)

    def first(self, name, when=None):
        if name not in self.row:
            self.row[name] = self.now() if when is None else when
            if self._http:
                self._http[name] = self.row[name]
        return self.row[name]

    def request(self, content, protocol, logical=None):
        row = self.row
        row["protocol"] = protocol
        row["dispatches"] += 1
        self._reset_stream_state()
        if protocol == "HTTP":
            row["sse_control_version"] = SSE_CONTROL_VERSION
            for key in self._http:
                row.pop(key, None)
            for key in (
                "tls_handshake_ms",
                "tls_end_ms",
                "reused",
                "sent_ms",
                "send_start_ms",
                "send_ms",
                "tcp_ms",
                "dns_ms",
                "pool_wait_ms",
            ):
                row.pop(key, None)
            self._started.clear()
            self._http = {}
            row.setdefault("http_attempts", []).append(self._http)
            self._tunnel = False
            self.http_response = None
        row["body_bytes"] = len(content)
        sent = json.loads(content)
        row["incremental"] = bool(sent.get("previous_response_id"))
        if logical is None:
            logical = {k: v for k, v in sent.items() if k != "type"}
        row["request_hash"] = fingerprint(logical)
        row["full_body_bytes"] = len(
            json.dumps(logical, ensure_ascii=False, separators=(",", ":")).encode()
        )
        row["high"] = get(logical.get("reasoning"), "effort") == "high"
        row["store_false"] = logical.get("store") is False
        row["tools"] = len(logical.get("tools", []))
        row["input_items"] = len(sent.get("input", []))
        row["input_full_items"] = len(logical.get("input", []))

    def raw(self):
        self.last_raw = self.now()
        self.first("first_raw_ms", self.last_raw)
        self._raw += 1

    def network(self, data, *, websocket=False):
        # Timestamp decrypted user-space reads. For WS we match each completed
        # message to the read containing its last byte, including continuations.
        when = self.now()
        self.row["network_reads"].append([when, len(data)])
        if not websocket:
            self.wire_ms = when
            return
        self.buffer.extend(data)
        offset = 0
        while len(self.buffer) - offset >= 2:
            first, second = self.buffer[offset], self.buffer[offset + 1]
            size = second & 127
            n = 8 if size == 127 else 2 if size == 126 else 0
            if len(self.buffer) - offset < 2 + n:
                break
            if n:
                size = int.from_bytes(self.buffer[offset + 2 : offset + 2 + n], "big")
            end = offset + 2 + n + (4 if second & 128 else 0) + size
            if end > len(self.buffer):
                break
            if first & 128 and (first & 15) < 8:
                self.frames.append((when, len(self.row["network_reads"])))
            offset = end
        if offset:
            del self.buffer[:offset]

    def read(self):
        self.last_read = self.now()
        self.first("first_read_ms", self.last_read)

    def decoded(self, event):
        stamp = self.last_decoded = self.now()
        row = self.row
        row.setdefault("first_event_ms", stamp)
        kind = KINDS.get(get(event, "type"), "other")
        row["events"].append([stamp, kind, self._raw])
        # Like magpie's Responses classifier, distinguish content (including
        # reasoning and tool starts) from text and actual provider callbacks.
        filled = kind in CONTENT and bool(str(get(event, "delta", "") or "").strip())
        if filled:
            row.setdefault("first_content_ms", stamp)
        if kind == "item":
            if "first_item_ms" not in row:
                row["first_item_ms"] = stamp
                if self.wire_ms is not None:
                    row["first_item_network_ms"] = self.wire_ms
            item_type = get(get(event, "item"), "type")
            if item_type == "reasoning":
                row.setdefault("first_reasoning_item_ms", stamp)
            elif item_type in ("function_call", "custom_tool_call"):
                row.setdefault("first_tool_ms", stamp)
                row.setdefault("first_content_ms", stamp)
        if kind == "created":
            row.setdefault("created_ms", stamp)
            if self.wire_ms is not None:
                row.setdefault("created_network_ms", self.wire_ms)
            response = get(event, "response")
            model = get(response, "model")
            row["model_ack"] = (
                model if model in {"gpt-6.2-sol", "gpt-6.3-astra"} else "other"
            )
            row["high_ack"] = get(get(response, "reasoning"), "effort") == "high"
            row["parent_ack"] = bool(get(response, "previous_response_id"))
        if kind == "server":
            values = get(event, "timing_metrics")
            if isinstance(values, dict):
                row["server_ms"] = {
                    k: v
                    for k, v in values.items()
                    if re.fullmatch(r"[a-z_]{1,60}", k) and type(v) in (int, float)
                }
        if filled:
            row.setdefault("first_" + kind + "_ms", stamp)
            row["last_" + kind + "_ms"] = stamp
            if self.wire_ms is not None:
                row.setdefault("first_" + kind + "_network_ms", self.wire_ms)
                row.setdefault(
                    kind + "_network_to_decode_ms", round(stamp - self.wire_ms, 3)
                )
                row["last_" + kind + "_network_ms"] = self.wire_ms
            if kind in BODIES and "useful_ms" not in row:
                row["useful_ms"] = stamp
                if self.wire_ms is not None:
                    row["useful_network_ms"] = self.wire_ms
                    row["network_to_decode_ms"] = round(stamp - self.wire_ms, 3)
                if self.last_read is not None:
                    row["read_to_decode_ms"] = round(stamp - self.last_read, 3)
                    row["useful_read_ms"] = self.last_read
                if self.last_raw is not None:
                    row["raw_to_decode_ms"] = round(stamp - self.last_raw, 3)
                    row["useful_raw_ms"] = self.last_raw
            if kind in BODIES:
                self.meaningful.append(stamp)
                row["last_useful_ms"] = stamp
        if kind == "args_done":
            row["args_done_ms"] = stamp
            row["args_done_network_ms"] = self.wire_ms
        if kind in {"completed", "incomplete", "failed", "error"}:
            row["terminal"] = kind
            row["terminal_ms"] = stamp
            if self.wire_ms is not None:
                row["terminal_network_ms"] = self.wire_ms
            self.response = get(event, "response")
            usage = get(self.response, "usage")
            if usage is not None:
                for k, owner, prop in [
                    ("input", usage, "input_tokens"),
                    ("output", usage, "output_tokens"),
                    ("cached", get(usage, "input_tokens_details"), "cached_tokens"),
                    (
                        "reasoning",
                        get(usage, "output_tokens_details"),
                        "reasoning_tokens",
                    ),
                    ("total", usage, "total_tokens"),
                ]:
                    value = get(owner, prop)
                    if type(value) is int:
                        row[k + "_tokens"] = value

    def callback(self, kind, fragment):
        if not fragment or not fragment.strip():
            return
        row = self.row
        now = self.now()
        if "provider_ms" not in row:
            row["provider_ms"] = now
            if self.last_decoded is not None:
                row["decode_to_provider_ms"] = round(now - self.last_decoded, 3)
        if "provider_" + kind + "_ms" not in row:
            row["provider_" + kind + "_ms"] = now
            if self.last_decoded is not None:
                row[kind + "_decode_to_provider_ms"] = round(now - self.last_decoded, 3)
        if (
            kind == "text"
            and not self.sentences
            and re.search(r"[。！？!?\n]|\.($|\s)", fragment)
        ):
            row["sentence_ready_ms"] = now
            self.sentences = True

    def finish(self):
        row = self.row
        row["elapsed_ms"] = self.now()
        events = row["events"]
        row["event_count"] = len(events)
        row["reads"] = self._raw
        row["network_read_count"] = len(row["network_reads"])
        row["network_bytes"] = sum(n for _, n in row["network_reads"])
        row["counts"] = dict(Counter(v[1] for v in events))
        stamps = [x[0] for x in events]
        output = [x[0] for x in events if x[1] in BODIES]
        for group, times in (("event", stamps), ("output", output)):
            gaps = [b - a for a, b in itertools.pairwise(times)]
            if gaps:
                for q in [50, 90]:
                    row[f"{group}_gap_p{q}_ms"] = round(quantile(gaps, q), 3)
                row[group + "_gap_max_ms"] = round(max(gaps), 3)
        waits = [0, *output, row["elapsed_ms"]]
        row["max_silence_ms"] = round(
            max(b - a for a, b in itertools.pairwise(waits)), 3
        )
        endpoints = [0, *self.meaningful, row["elapsed_ms"]]
        row["effective_silence_ms"] = round(
            max(b - a for a, b in itertools.pairwise(endpoints)), 3
        )
        if "useful_ms" in row:
            row["burst_ms"] = round(row["last_useful_ms"] - row["useful_ms"], 3)
        row["retries"] = max(0, row["dispatches"] - 1)
        row["interrupted"] = bool(
            "sent_ms" in row
            and not row["success"]
            and not row.get("terminal")
            and row.get("status", 200) < 400
        )
        add_stages(row)
        return row

    def _http_fields(self, **values):
        # Keep only the latest attempt in the flat report. Preserve each
        # attempt separately, including failures before the POST was written.
        self._http.update(values)
        self.row.update(values)

    def _begin_http_phase(self, phase, kind, info, now):
        if kind == "connect_tcp":
            stage = "connect"
        elif kind == "start_tls":
            # With an HTTPS proxy the outer TLS belongs to the connection.
            # httpcore reports the post-CONNECT handshake as proxy.start_tls.
            outer = self._tunnel and phase == "connection.start_tls"
            stage = "proxy_tls" if outer else "tls"
        elif kind in (
            "send_request_headers",
            "send_request_body",
            "receive_response_headers",
        ):
            method = get(info.get("request"), "method")
            if method == b"CONNECT":
                stage = "proxy_connect"
            elif method == b"POST":
                stage = {
                    "send_request_headers": "send_headers",
                    "send_request_body": "send_body",
                    "receive_response_headers": "headers",
                }[kind]
            else:
                return
        else:
            return
        self._started[phase] = (stage, now)
        if stage in ("connect", "tls", "proxy_tls"):
            self._http_fields(**{stage + "_start_ms": now})
        elif kind == "send_request_headers":
            if stage == "proxy_connect":
                self._http_fields(proxy_connect_start_ms=now)
            else:
                self._http_fields(send_headers_ms=now)
        elif stage == "send_body":
            self._http_fields(send_start_ms=now)

    async def httpcore(self, name, info):
        phase, status = name.rsplit(".", 1)
        kind = phase.rsplit(".", 1)[-1]
        now = self.now()
        if status == "started":
            self._begin_http_phase(phase, kind, info, now)
            return
        if phase not in self._started:
            return
        stage, start = self._started.pop(phase)
        if stage == "proxy_connect":
            start = self._http.get("proxy_connect_start_ms", start)
        duration = round(now - start, 3)
        if status == "failed":
            self._http_fields(
                failed_phase=stage, **{"failed_" + stage + "_ms": duration}
            )
        elif status == "complete":
            if stage == "proxy_connect" and kind == "receive_response_headers":
                code = info["return_value"][1]
                self._http_fields(proxy_connect_ms=duration, proxy_status=code)
                if not 200 <= code < 300:
                    self._http_fields(failed_phase=stage)
            elif stage in ("tls", "proxy_tls"):
                self._http_fields(**{stage + "_ms": duration, stage + "_end_ms": now})
            elif stage == "connect":
                self._http_fields(connect_ms=duration)
            elif stage == "send_body":
                self.row["sends"] += 1
                self._http_fields(send_ms=duration, sent_ms=now)
            elif stage == "headers":
                self._http_fields(headers_ms=now)


@dataclass
class _ConnectionTimes:
    created: float
    written: float | None = None
    idle: float | None = None

    def sample(self):
        now = time.monotonic()
        fields = {"age_ms": now - self.created}
        if self.idle is not None:
            fields["idle_ms"] = now - self.idle
        if self.written is not None:
            fields.update(
                last_write_ms=self.written - self.created,
                since_write_ms=now - self.written,
            )
        return {key: round(value * 1000, 3) for key, value in fields.items()}


def instrument(stack: ExitStack):
    """Use event-loop and library hooks without changing application payloads."""
    loop = asyncio.get_running_loop()
    stack.callback(prewarmed.clear)
    stack.callback(watching.clear)
    stack.callback(protocols.clear)

    def wrapper(owner, method):
        def install(fn):
            original = getattr(owner, method)

            @wraps(original)
            def wrapped(*args, **kwargs):
                return fn(original, *args, **kwargs)

            stack.enter_context(patch.object(owner, method, wrapped))
            return wrapped

        return install

    def timed(owner, method, field):
        @wrapper(owner, method)
        async def measure(original, *args, **kwargs):
            trace = current.get()
            attempt = (
                trace._http
                if trace and trace.row.get("protocol", "").startswith("HTTP")
                else None
            )
            start = clock()
            try:
                return await original(*args, **kwargs)
            finally:
                elapsed = (clock() - start) * 1000
                if attempt is not None:
                    attempt[field] = round(attempt.get(field, 0) + elapsed, 3)
                    if attempt is trace._http:
                        trace.row[field] = attempt[field]
                elif trace:
                    trace.add(field, elapsed)

    timed(loop, "getaddrinfo", "dns_ms")
    timed(loop, "sock_connect", "tcp_ms")
    timed(AsyncPoolRequest, "wait_for_connection", "pool_wait_ms")

    @wrapper(asyncio.sslproto.SSLProtocol, "_start_handshake")
    def tls_start(original, self, *args, **kwargs):
        self.bench_time = (current.get(), clock())
        return original(self, *args, **kwargs)

    @wrapper(asyncio.sslproto.SSLProtocol, "_on_handshake_complete")
    def tls_end(original, self, *args, **kwargs):
        t0 = getattr(self, "bench_time", None)
        self.bench_time = None
        if (
            t0
            and t0[0]
            and not (args[0] if args else kwargs.get("handshake_exc"))
            and t0[0].row.get("protocol") not in ("HTTP", "HTTP/1.1", "HTTP/2")
        ):
            # An HTTPS proxy may complete the first handshake before the
            # origin fails. Publish only the last handshake of a successful WS.
            t0[0]._ws_tls = (round((clock() - t0[1]) * 1000, 3), t0[0].now())
        return original(self, *args, **kwargs)

    @wrapper(AnyIOStream, "read")
    async def sse_wire(original, self, *args, **kwargs):
        data = await original(self, *args, **kwargs)
        trace = current.get()
        if trace and data and "sent_ms" in trace.row:
            trace.network(data)
        return data

    @wrapper(aiohttp.client_proto.ResponseHandler, "data_received")
    def ws_wire(original, self, data):
        trace = protocols.get(id(self))
        if trace:
            trace.network(data, websocket=True)
        return original(self, data)

    # Observe actual pool decisions, never probe by reading from the socket.
    # A sweep may evict several unrelated connections. Keep the events distinct
    # from the idle duration of the connection that actually served this POST.
    timings = WeakKeyDictionary()
    pending = WeakSet()

    @wrapper(AsyncHTTP11Connection, "__init__")
    def create(original, self, *args, **kwargs):
        original(self, *args, **kwargs)
        timings[self] = _ConnectionTimes(time.monotonic())

    @wrapper(AsyncHTTP11Connection, "_send_request_body")
    async def write(original, self, request):
        await original(self, request)
        if request.method == b"POST" and self in timings:
            timings[self].written = time.monotonic()

    def record(conn, reason):
        timing = timings.get(conn)
        if timing is None or timing.idle is None:
            return
        times = timing.sample()
        timing.idle = None
        trace = current.get()
        if trace is None or not trace._http:
            return
        events = trace._http.setdefault("pool_events", [])
        events.append({"reason": reason, **times})
        trace.row["pool_events"] = events
        if reason == "reused":
            trace._http_fields(**{f"connection_{k}": v for k, v in times.items()})

    @wrapper(AsyncHTTP11Connection, "has_expired")
    def expired(original, self):
        result = original(self)
        if result and self in timings and timings[self].idle is not None:
            deadline = self._expire_at
            timed_out = deadline is not None and time.monotonic() > deadline
            record(self, "local_expiry" if timed_out else "idle_readable")
        return result

    @wrapper(AsyncHTTP11Connection, "aclose")
    async def close_idle(original, self):
        record(self, "pool_close")
        return await original(self)

    @wrapper(AsyncHTTP11Connection, "handle_async_request")
    async def checkout(original, self, request):
        if request.method == b"POST" and current.get() is not None:
            record(self, "reused")
            pending.add(self)
        elif self in timings:
            timings[self].idle = None
            timings[self].written = None
        return await original(self, request)

    @wrapper(AsyncHTTP11Connection, "_response_closed")
    async def release(original, self):
        await original(self)
        if self in pending:
            pending.discard(self)
            idle = self.is_idle()
            if idle and self in timings:
                timings[self].idle = time.monotonic()
            trace = current.get()
            if trace and trace._http:
                trace._http_fields(returned_idle=idle)

    @wrapper(AsyncTunnelHTTPConnection, "handle_async_request")
    async def tunnel(original, self, request, *args, **kwargs):
        trace = current.get()
        callback = request.extensions.get("trace")
        if trace and getattr(callback, "previous", callback) == trace.httpcore:
            trace._tunnel = True
        return await original(self, request, *args, **kwargs)

    @wrapper(httpx.AsyncClient, "send")
    async def http(original, self, request, *args, **kwargs):
        trace = current.get()
        if trace and request.url.path.endswith("/responses"):
            trace.request(request.content, "HTTP")
            trace._http_fields(http_dispatch_ms=trace.now())
            request.extensions["trace"] = trace.httpcore
            response = await original(self, request, *args, **kwargs)
            trace.http_response = response
            trace.row["protocol"] = response.http_version
            trace._http_fields(
                status=response.status_code, httpx_headers_ms=trace.now()
            )
            if "send_headers_ms" in trace._http:
                trace._http_fields(reused="connect_start_ms" not in trace._http)
            trace._http_fields(
                connection_close="close"
                in [
                    token.strip().lower()
                    for token in response.headers.get("connection", "").split(",")
                ]
            )
            trace.opened(response.headers)
            return response
        return await original(self, request, *args, **kwargs)

    @wrapper(httpx.Response, "aiter_raw")
    async def raw(original, self, *args, **kwargs):
        trace = current.get()
        tracked = trace is not None and self is trace.http_response
        async for b in original(self, *args, **kwargs):
            if tracked:
                trace.raw()
            yield b
        # Only natural exhaustion counts. Cancellation and [DONE] are not EOF.
        if tracked:
            trace.first("http_eof_ms")

    @wrapper(httpx.Response, "aiter_bytes")
    async def decoded_bytes(original, self, *args, **kwargs):
        trace = current.get()
        async for b in original(self, *args, **kwargs):
            if trace and self is trace.http_response:
                trace.read()
            yield b

    @wrapper(AsyncStream, "__aiter__")
    async def sse(original, self):
        trace = current.get()
        tracked = trace is not None and self.response is trace.http_response
        draining = tracked and getattr(self, "draining", False)
        if draining:
            trace.first("drain_start_ms")
        try:
            async for event in original(self):
                if tracked:
                    trace.decoded(event)
                yield event
        finally:
            if draining:
                trace.first("drain_end_ms")

    @wrapper(codex_socket.SocketPool, "_connect")
    async def connect(original, self, route):
        trace = current.get()
        start = clock()
        if trace:
            trace._ws_tls = None
            for key in (
                "tls_handshake_ms",
                "tls_end_ms",
                "ws_upgrade_ms",
                "ws_ready_ms",
                "ws_connect_ms",
            ):
                trace.row.pop(key, None)
        conn = await original(self, route)
        if trace:
            if trace._ws_tls:
                trace.row["tls_handshake_ms"], trace.row["tls_end_ms"] = trace._ws_tls
            trace.row["ws_connect_ms"] = round((clock() - start) * 1000, 3)
            trace.row["ws_ready_ms"] = trace.now()
            trace.row["reused"] = False
            trace.row["ws_deflate"] = bool(conn.ws.compress)
            trace.row["has_turn_state"] = (
                "x-codex-turn-state" in conn.ws._response.headers
            )
            if "tls_end_ms" in trace.row:
                trace.row["ws_upgrade_ms"] = round(
                    trace.row["ws_ready_ms"] - trace.row["tls_end_ms"], 3
                )
        return conn

    @wrapper(codex_socket.SocketPool, "_find_idle")
    def find_idle(original, self, route):
        trace = current.get()
        start = clock()
        conn = original(self, route)
        if trace:
            trace.add("pool_lookup_ms", (clock() - start) * 1000)
            trace.row["reused"] = bool(conn)
        return conn

    @wrapper(codex_socket.SocketPool, "stream")
    @asynccontextmanager
    async def ws_stream(original, self, route, body, *args, **kwargs):
        trace = current.get()
        if trace:
            trace.logical = body
        try:
            async with original(self, route, body, *args, **kwargs) as events:
                if trace and events is None:
                    trace.row["fallbacks"] += 1
                try:
                    yield events
                finally:
                    if events is not None:
                        watching.pop(id(events.conn.ws), None)
        finally:
            if trace:
                if trace._ws_id is not None:
                    watching.pop(trace._ws_id, None)
                    trace._ws_id = None
                if trace.protocol is not None:
                    protocols.pop(trace.protocol, None)
                    trace.protocol = None
                trace.logical = None

    @wrapper(aiohttp.ClientWebSocketResponse, "send_str")
    async def ws_send(original, self, data, *args, **kwargs):
        trace = current.get()
        if trace:
            ws_id = id(self)
            watching[ws_id] = trace
            trace._ws_id = ws_id
            conn = getattr(getattr(self, "_response", None), "connection", None)
            proto = getattr(conn, "protocol", None) if conn is not None else None
            trace.protocol = id(proto) if proto is not None else None
            if trace.protocol is not None:
                protocols[trace.protocol] = trace
            trace.request(data.encode(), "WS", getattr(trace, "logical", None))
            trace.row["prewarm_hit"] = self in prewarmed
            if trace.row["prewarm_hit"]:
                prewarmed.discard(self)
            trace.row["send_start_ms"] = trace.now()
        try:
            result = await original(self, data, *args, **kwargs)
        except BaseException:
            if trace:
                watching.pop(id(self), None)
                if trace._ws_id == id(self):
                    trace._ws_id = None
                if trace.protocol is not None:
                    protocols.pop(trace.protocol, None)
                    trace.protocol = None
            raise
        if trace:
            trace.row["sends"] += 1
            trace.row["sent_ms"] = trace.now()
            trace.row["send_ms"] = round(
                trace.row["sent_ms"] - trace.row["send_start_ms"], 3
            )
            headers = getattr(getattr(self, "_response", None), "headers", None)
            if headers is not None:
                trace.opened(headers)
        return result

    @wrapper(aiohttp.ClientWebSocketResponse, "receive")
    async def ws_read(original, self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        trace = watching.get(id(self))
        if trace and result.type in (
            aiohttp.WSMsgType.TEXT,
            aiohttp.WSMsgType.BINARY,
        ):
            if trace.frames:
                trace.wire_ms, trace._raw = trace.frames.popleft()
                trace.last_raw = trace.wire_ms
                trace.row.setdefault("first_raw_ms", trace.wire_ms)
            else:
                trace.wire_ms = None
                trace.row["unmatched_frames"] = trace.row.get("unmatched_frames", 0) + 1
            trace.read()
            trace.first("first_frame_ms")
        return result

    @wrapper(codex_socket.SocketStream, "__anext__")
    async def ws_decode(original, self):
        event = await original(self)
        trace = current.get()
        if trace:
            trace.decoded(event)
        return event
