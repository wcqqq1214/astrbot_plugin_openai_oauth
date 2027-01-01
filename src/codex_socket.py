"""Connection-scoped Codex Responses streams with exclusive, nonblocking leases."""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import Context
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import aiohttp

from .codex_stream import StreamInterrupted, has_hosted_output
from .continuation import Continuation, digest
from .credential_store import DIRECT_PROXY
from .oauth import CODEX_BASE
from .provider_routing import RequestBudget

_STDLIB_PROXY_BYPASS = proxy_bypass
_UNSET = object()

_URL = CODEX_BASE.replace("https://", "wss://", 1) + "/responses"
_BETA = "responses_websockets=2026-02-06"
_MAX_MESSAGE = 16 * 1024 * 1024
_MAX_IDLE = 8
_MAX_CONNECTIONS = 100
_MAX_AGE = 55 * 60
_IDLE_SECONDS = 120
_COOLDOWN = 300
_SIZE_TTL = 600
_MAX_HANDSHAKE = 15
_SIZE_HEADER = "x-codex-websocket-max-message-bytes"
_RESERVED = {
    "connection",
    "upgrade",
    "host",
    "content-length",
    "content-type",
    "accept-encoding",
    "openai-beta",
    "authorization",
    "proxy-authorization",
    "x-codex-turn-state",
}


class SocketUnavailable(RuntimeError):
    """No request body has been sent. A full HTTP attempt is safe."""


class SocketStatusError(RuntimeError):
    """Preserve the status for existing credential and rate-limit handling."""

    def __init__(self, status: int, body: dict | None = None, headers: Any = None):
        super().__init__(f"Codex WebSocket request rejected (HTTP {status}).")
        self.status_code = status
        self.body = body
        self.headers = headers


class ContinuationMiss(RuntimeError):
    """The backend explicitly rejected a continuation before starting it."""


class UnsupportedSocketRequest(RuntimeError):
    """The peer explicitly refused the request on this WebSocket."""


class _MessageTooLarge(UnsupportedSocketRequest):
    """Only messages at least this large need to use HTTP."""


def _normalize_proxy_url(proxy: str) -> str:
    value = proxy.strip()
    if not value:
        return ""
    return value if "://" in value else f"http://{value}"


def _host_matches_no_proxy(host: str, scheme: str, port: int, no_proxy: str) -> bool:
    for raw in no_proxy.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if "://" in entry:
            parsed = urlsplit(entry)
            if parsed.scheme and parsed.scheme != scheme:
                continue
            target_host = (parsed.hostname or "").lower()
            try:
                target_port = parsed.port
            except ValueError:
                continue
            if not target_host:
                continue
            if target_port is not None and target_port != port:
                continue
            if host == target_host:
                return True
            continue
        target_port = None
        target_host = entry
        if entry.startswith("["):
            bracket = entry.find("]")
            if bracket < 0:
                continue
            target_host = entry[1:bracket]
            rest = entry[bracket + 1 :]
            if rest.startswith(":"):
                if not rest[1:].isdecimal():
                    continue
                target_port = int(rest[1:])
        elif ":" in entry:
            host_part, _, port_part = entry.rpartition(":")
            if not port_part.isdecimal():
                continue
            target_host = host_part
            target_port = int(port_part)
        if target_port is not None and target_port != port:
            continue
        if target_host.startswith("."):
            if host.endswith(target_host) and len(host) > len(target_host):
                return True
        elif host == target_host or host.endswith("." + target_host):
            return True
    return False


def resolve_proxy(explicit: str = "") -> str:
    """Resolve the WebSocket proxy using HTTPX-compatible HTTPS/NO_PROXY rules."""
    if explicit == DIRECT_PROXY:
        return ""
    if explicit:
        return _normalize_proxy_url(explicit)
    parsed = urlsplit(_URL)
    host = (parsed.hostname or "chatgpt.com").lower()
    port = parsed.port or 443
    if proxy_bypass is not _STDLIB_PROXY_BYPASS and proxy_bypass(host):
        return ""
    env = getproxies()
    no_proxy = env.get("no", "")
    if no_proxy:
        if _host_matches_no_proxy(host, "https", port, no_proxy):
            return ""
    elif proxy_bypass(host):
        return ""
    return _normalize_proxy_url(env.get("https") or env.get("all") or "")


@dataclass(frozen=True, repr=False)
class SocketRoute:
    source: str
    owner: bytes
    scope: bytes | None
    headers: dict[str, str]
    proxy: str | None
    timeout: float | None
    auto: bool
    incremental: bool
    tag: object = None

    @classmethod
    def create(
        cls,
        *,
        source: str,
        owner: bytes | None = None,
        session: bytes | None,
        model: str,
        token: str,
        headers: dict[str, str],
        proxy: str,
        timeout: float | None,
        auto: bool,
        incremental: bool,
        tag: object = None,
    ) -> SocketRoute:
        # aiohttp resolves wss_proxy separately from the HTTPS proxy used by
        # httpx. Keep the HTTP route, including explicit proxy credentials.
        proxy = resolve_proxy(proxy)
        if owner is None:
            if not isinstance(tag, bytes):
                raise ValueError("Missing socket login generation")
            owner = digest([tag.hex(), proxy])
        clean = {
            k.lower(): v
            for k, v in headers.items()
            if isinstance(v, str)
            and k.lower() not in _RESERVED
            and not k.lower().startswith("sec-websocket-")
        }
        clean["authorization"] = f"Bearer {token}"
        clean["openai-beta"] = _BETA
        scope = (
            digest([session.hex(), model, sorted(clean.items()), proxy])
            if session
            else None
        )
        return cls(
            source,
            owner,
            scope,
            clean,
            proxy or None,
            timeout,
            auto,
            incremental,
            tag=tag,
        )


@lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    try:
        from astrbot.utils.http_ssl_common import build_ssl_context_with_certifi
    except ImportError:
        return ssl.create_default_context()
    return build_ssl_context_with_certifi()


async def _no_redirect(*args: Any) -> None:
    raise SocketUnavailable("Codex WebSocket redirect refused.")


@dataclass(eq=False, repr=False)
class _Connection:
    source: str
    owner: bytes
    scope: bytes | None
    ws: aiohttp.ClientWebSocketResponse
    opened: float
    max_bytes: int = _MAX_MESSAGE
    tag: object = None
    previous: Continuation | None = None
    last_response_id: str | None = None
    pending: asyncio.Task | None = None

    async def close(self) -> None:
        self.previous = None
        self.last_response_id = None
        if self.pending is not None:
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
            self.pending = None
        with suppress(TimeoutError, aiohttp.ClientError, OSError):
            async with asyncio.timeout(1):
                await self.ws.close()

    async def receive(self, timeout: float | None) -> dict:
        try:
            async with asyncio.timeout(timeout):
                if self.pending is not None:
                    msg = await self.pending
                    self.pending = None
                else:
                    msg = await self.ws.receive()
            if msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 1009:
                raise _MessageTooLarge("The peer rejected a large WebSocket message.")
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise StreamInterrupted("Codex WebSocket ended before completion.")
            frame = json.loads(msg.data)
            if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
                raise StreamInterrupted("Invalid Codex WebSocket event.")
            return frame
        except TimeoutError:
            raise StreamInterrupted("Codex WebSocket idle timeout.") from None
        except (ValueError, OSError, aiohttp.ClientError, RecursionError):
            raise StreamInterrupted("Codex WebSocket read failed.") from None


class SocketStream:
    """Deliver decoded events one at a time to the existing Responses consumer."""

    def __init__(
        self, conn: _Connection, route: SocketRoute, body: dict, previous: str | None
    ):
        self.conn = conn
        self.route = route
        self.body = body
        self.previous = previous
        self.created = False
        self.completed = False
        self.response_id: str | None = None

    def __aiter__(self):
        return self

    def _check_error_identity(self, event: dict, response: dict) -> None:
        # A reused socket can deliver a previous turn's failure after the next
        # send. Only response.created binds an ID to this request. A protocol
        # rejection (e.g. previous_response_not_found) can have no ID at all.
        bound = self.response_id
        for obj, key in (
            (event, "response_id"),
            (response, "id"),
            (event.get("error"), "response_id"),
            (response.get("error"), "response_id"),
        ):
            if not isinstance(obj, dict) or obj.get(key) is None:
                continue
            value = obj[key]
            if (
                not isinstance(value, str)
                or not value
                or (bound is not None and value != bound)
                or (not self.created and self.conn.last_response_id is not None)
            ):
                raise StreamInterrupted("Unbound Codex WebSocket error.")
            bound = value

    async def __anext__(self) -> dict:
        if self.completed:
            raise StopAsyncIteration
        try:
            event = await self.conn.receive(self.route.timeout)
        except UnsupportedSocketRequest:
            if self.created:
                raise StreamInterrupted(
                    "Codex WebSocket closed mid-response."
                ) from None
            raise
        kind = event["type"]
        response = event.get("response") or {}
        if not isinstance(response, dict):
            raise StreamInterrupted("Invalid Codex response envelope.")
        if response.get("previous_response_id", self.previous) != self.previous or (
            self.created
            and (
                response.get("id", self.response_id) != self.response_id
                or event.get("response_id", self.response_id) != self.response_id
            )
        ):
            raise StreamInterrupted("Mismatched Codex response.")
        if self.previous and (
            response.get("model", self.body.get("model")) != self.body.get("model")
        ):
            raise StreamInterrupted("Mismatched Codex continuation model.")
        if kind in ("error", "response.failed"):
            self._check_error_identity(event, response)
            # Let the common consumer account for an executed tool and quota
            # before any status-based continuation or transport fallback.
            if has_hosted_output(response.get("output")):
                return event
            error = event.get("error") or response.get("error") or event
            code = error.get("code") if isinstance(error, dict) else None
            if (
                self.previous
                and not self.created
                and code == "previous_response_not_found"
            ):
                raise ContinuationMiss("Codex no longer has the previous response.")
            status = event.get("status") or event.get("status_code")
            if not status and isinstance(error, dict):
                status = error.get("status") or error.get("status_code")
            too_large = status == 413 or code == "payload_too_large"
            if (
                too_large
                or status == 426
                or code == "websocket_connection_limit_reached"
            ):
                if self.created:
                    raise StreamInterrupted(
                        "Codex refused a WebSocket after response creation."
                    )
                if too_large:
                    raise _MessageTooLarge("Codex rejected a large WebSocket message.")
                raise UnsupportedSocketRequest("Codex refused this WebSocket request.")
            if isinstance(status, int) and 400 <= status < 600:
                raise SocketStatusError(status, {"error": error})
            return event
        if kind == "response.created":
            if (
                self.created
                or not isinstance(response.get("id"), str)
                or not response["id"]
                or response["id"] == self.previous
                or response["id"] == self.conn.last_response_id
                or event.get("response_id", response["id"]) != response["id"]
                or response.get("previous_response_id") != self.previous
            ):
                raise StreamInterrupted("Codex did not confirm the requested history.")
            self.created = True
            self.response_id = response.get("id")
        elif kind.startswith("response.") and not self.created:
            raise StreamInterrupted("Codex event arrived before response.created.")
        if kind == "response.completed":
            if (
                response.get("id") != self.response_id
                or response.get("status") != "completed"
                or response.get("error")
                or response.get("incomplete_details")
            ):
                raise StreamInterrupted("Invalid Codex completion.")
            self.completed = True
            self.conn.last_response_id = self.response_id
            if self.route.incremental and self.route.scope:
                self.conn.previous = Continuation.completed(self.body, response)
        return event


def _encode(body: dict) -> str:
    return json.dumps(
        {"type": "response.create", **body},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


class SocketPool:
    """Keep only healthy, completed sockets. A busy socket is never queued on."""

    def __init__(self):
        self._client: aiohttp.ClientSession | None = None
        self._owners: dict[str, bytes] = {}
        self._tags: dict[str, object] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._size_limits: dict[str, tuple[int, float]] = {}
        self._idle: dict[_Connection, asyncio.TimerHandle] = {}
        self._active: set[_Connection] = set()
        self._closing: set[asyncio.Task] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._closed = False

    def _drop(self, conn: _Connection) -> None:
        timer = self._idle.pop(conn, None)
        if timer is None:
            return
        timer.cancel()
        self._retire(conn)

    def _retire(self, conn: _Connection) -> None:
        task = asyncio.create_task(conn.close(), context=Context())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard, context=Context())

    def bind(self, source: str, owner: bytes, *, tag: object = None) -> None:
        if self._owners.get(source) == owner:
            self._tags[source] = tag
            return
        self._owners[source] = owner
        self._tags[source] = tag
        self._failures.pop(source, None)
        self._size_limits.pop(source, None)
        for conn in list(self._idle):
            if conn.source == source:
                self._drop(conn)

    def invalidate(self, source: str, *, keep_tag: object = _UNSET) -> None:
        """Drop idle sockets and cached limits/cooldowns for a source."""
        if keep_tag is not _UNSET and self._tags.get(source) == keep_tag:
            for conn in list(self._idle):
                if conn.source == source and conn.tag != keep_tag:
                    self._drop(conn)
            return
        self._owners.pop(source, None)
        self._tags.pop(source, None)
        self._failures.pop(source, None)
        self._size_limits.pop(source, None)
        for conn in list(self._idle):
            if conn.source == source and (keep_tag is _UNSET or conn.tag != keep_tag):
                self._drop(conn)

    def schedule_close(self) -> None:
        """Best-effort close when a Provider is garbage-collected without terminate()."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._start_close, context=Context())
        except RuntimeError:
            # The owning event loop finished shutting down.
            return

    def _start_close(self) -> None:
        if self._closed or self._cleanup_task is not None:
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(self.close(), context=Context())
        self._cleanup_task = task

        def _done(finished: asyncio.Task) -> None:
            if self._cleanup_task is finished:
                self._cleanup_task = None

        task.add_done_callback(_done, context=Context())

    async def close(self) -> None:
        self._closed = True
        for conn in list(self._idle):
            self._drop(conn)
        current = asyncio.current_task()
        pending = tuple(t for t in self._closing if t is not current)
        await asyncio.gather(
            *(conn.close() for conn in self._active),
            *pending,
            return_exceptions=True,
        )
        self._closing.difference_update(pending)
        self._active.clear()
        if self._client is not None:
            await self._client.close()
        self._owners.clear()
        self._tags.clear()
        self._failures.clear()
        self._size_limits.clear()

    def _failed(self, route: SocketRoute) -> None:
        if route.owner != self._owners.get(route.source):
            return
        now = asyncio.get_running_loop().time()
        count, until = self._failures.get(route.source, (0, 0))
        if until and now >= until:
            count, until = 0, 0
        if count >= 1:
            until = now + _COOLDOWN
        self._failures[route.source] = (count + 1, until)

    def _size_limit(self, source: str) -> int:
        limit = self._size_limits.get(source)
        if limit is not None:
            if asyncio.get_running_loop().time() < limit[1]:
                return min(limit[0], _MAX_MESSAGE)
            del self._size_limits[source]
        return _MAX_MESSAGE

    def _remember_limit(self, route: SocketRoute, max_bytes: int) -> None:
        if (
            self._closed
            or self._owners.get(route.source) != route.owner
            or max_bytes >= _MAX_MESSAGE
            or max_bytes > self._size_limit(route.source)
        ):
            return
        self._size_limits[route.source] = (
            max_bytes,
            asyncio.get_running_loop().time() + _SIZE_TTL,
        )

    def _find_idle(self, route: SocketRoute) -> _Connection | None:
        if route.scope is None:
            return None
        for conn in reversed(list(self._idle)):
            if (conn.source, conn.owner, conn.scope) != (
                route.source,
                route.owner,
                route.scope,
            ):
                continue
            if (
                conn.ws.closed
                or (conn.pending and conn.pending.done())
                or self._idle[conn].when() <= asyncio.get_running_loop().time()
            ):
                self._drop(conn)
                continue
            return conn
        return None

    def _keep(self, conn: _Connection) -> None:
        loop = asyncio.get_running_loop()
        idle = min(_IDLE_SECONDS, conn.opened + _MAX_AGE - loop.time())
        if (
            self._closed
            or conn.ws.closed
            or not conn.scope
            or idle <= 0
            or self._owners.get(conn.source) != conn.owner
        ):
            self._retire(conn)
            return
        while len(self._idle) >= _MAX_IDLE:
            self._drop(next(iter(self._idle)))
        self._idle[conn] = loop.call_later(idle, self._drop, conn, context=Context())
        # Continue servicing ping/pong and detect peer close while unused. A
        # successful checkout takes ownership of this same outstanding read.
        conn.pending = asyncio.create_task(conn.ws.receive(), context=Context())

        def finished(read: asyncio.Task) -> None:
            if conn.pending is read:
                self._drop(conn)

        conn.pending.add_done_callback(finished, context=Context())

    async def _connect(self, route: SocketRoute) -> _Connection:
        if self._client is None:
            self._loop = asyncio.get_running_loop()
            trace = aiohttp.TraceConfig()
            trace.on_request_redirect.append(_no_redirect)
            self._client = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                trace_configs=[trace],
                # Keep space for ordinary parallelism even when every idle
                # slot belongs to another session. Bound descriptor use too.
                connector=aiohttp.TCPConnector(limit=_MAX_CONNECTIONS + _MAX_IDLE),
            )
        handshake_timeout = (
            _MAX_HANDSHAKE
            if route.timeout is None
            else min(route.timeout, _MAX_HANDSHAKE)
        )
        try:
            async with asyncio.timeout(handshake_timeout):
                ws = await self._client.ws_connect(
                    _URL,
                    headers=route.headers,
                    proxy=route.proxy,
                    ssl=tls_context(),
                    heartbeat=30,
                    max_msg_size=_MAX_MESSAGE,
                )
        except aiohttp.ClientHttpProxyError as exc:
            if exc.status == 407:
                raise SocketStatusError(407, headers=exc.headers) from None
            raise SocketUnavailable(
                "Codex WebSocket proxy connection failed."
            ) from None
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status in (401, 407, 429):
                raise SocketStatusError(exc.status, headers=exc.headers) from None
            if not route.auto and exc.status in {408, 409, 500, 502, 503, 504, 529}:
                raise SocketStatusError(exc.status, headers=exc.headers) from None
            raise SocketUnavailable("Codex WebSocket upgrade refused.") from None
        except (OSError, aiohttp.ClientError, ValueError):
            raise SocketUnavailable("Codex WebSocket handshake failed.") from None
        # aiohttp does not expose the upgrade headers on its public WS API.
        # Keep the local ceiling even when this optional Codex hint is absent.
        headers = getattr(getattr(ws, "_response", None), "headers", {})
        value = headers.get(_SIZE_HEADER, "")
        ceiling = _MAX_MESSAGE
        if value.isascii() and value.isdecimal() and len(value) <= 12:
            ceiling = min(ceiling, int(value))
            self._remember_limit(route, ceiling)
        return _Connection(
            route.source,
            route.owner,
            route.scope,
            ws,
            asyncio.get_running_loop().time(),
            ceiling,
            tag=route.tag,
        )

    @asynccontextmanager
    async def stream(
        self,
        route: SocketRoute,
        body: dict,
        validate: Callable[[], None] | None = None,
        budget: RequestBudget | None = None,
    ) -> AsyncIterator[SocketStream | None]:
        """Yield None only when auto can safely fall back before sending a body."""
        if self._closed or self._owners.get(route.source) != route.owner:
            raise SocketUnavailable("Codex WebSocket account is no longer active.")
        _, until = self._failures.get(route.source, (0, 0))
        if route.auto and until > asyncio.get_running_loop().time():
            yield None
            return
        if (
            route.proxy and not route.proxy.lower().startswith(("http://", "https://"))
        ) or (
            {
                "type",
                "generate",
                "stream_id",
                "background",
                "previous_response_id",
                "conversation",
            }
            & body.keys()
        ):
            if not route.auto:
                raise SocketUnavailable("This request or proxy requires HTTP SSE.")
            yield None
            return
        # Size the actual wire message (possibly just a continuation). Do not
        # take a healthy connection away from a later, smaller turn on fallback.
        conn = self._find_idle(route)
        previous = conn.previous if conn and route.incremental else None
        try:
            wire = previous.extend(body) if previous else body
            message = _encode(wire)
            size = len(message.encode())
        except (ValueError, TypeError, RecursionError):
            if not route.auto:
                raise SocketUnavailable("Unsupported WebSocket request.") from None
            yield None
            return
        if size > self._size_limit(route.source) or (conn and size > conn.max_bytes):
            if not route.auto:
                raise SocketUnavailable("Codex WebSocket request is too large.")
            yield None
            return
        # No await between selecting and reserving an idle socket.
        if conn is not None:
            self._idle.pop(conn).cancel()
        try:
            if conn is None:
                try:
                    conn = await self._connect(route)
                except SocketUnavailable:
                    if self._closed or self._owners.get(route.source) != route.owner:
                        raise
                    self._failed(route)
                    if not route.auto:
                        raise
            if conn is None:
                yield None
                return
            if size > conn.max_bytes:
                # A new upgrade advertised a smaller limit. Nothing was sent.
                self._keep(conn)
                conn = None
                if not route.auto:
                    raise SocketUnavailable(
                        "The Codex WebSocket size limit was exceeded."
                    )
                yield None
                return
            self._active.add(conn)
            if validate:
                validate()
            if self._closed or self._owners.get(route.source) != route.owner:
                raise SocketUnavailable("Codex WebSocket account changed during setup.")
            conn.previous = None
            try:
                async with asyncio.timeout(route.timeout):
                    await conn.ws.send_str(message)
            except asyncio.CancelledError:
                # The frame may already be on the wire while send_str drains.
                if budget is not None:
                    budget.cancelled_during_send = True
                raise
            except (aiohttp.ClientError, OSError, RuntimeError):
                raise StreamInterrupted("Codex WebSocket send failed.") from None
            stream = SocketStream(conn, route, body, wire.get("previous_response_id"))
            yield stream
            if stream.completed and not self._closed:
                if self._owners.get(route.source) == route.owner:
                    self._failures.pop(route.source, None)
                self._active.discard(conn)
                self._keep(conn)
                conn = None
        except _MessageTooLarge:
            # A 1009/413 establishes an exclusive upper bound for this owner.
            self._remember_limit(route, size - 1)
            raise
        except (StreamInterrupted, UnsupportedSocketRequest):
            self._failed(route)
            raise
        finally:
            if conn is not None:
                self._active.discard(conn)
                await conn.close()
