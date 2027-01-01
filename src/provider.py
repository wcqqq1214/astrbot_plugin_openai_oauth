"""Codex provider adapter: credentials, retries and account routing."""

from __future__ import annotations

import asyncio
import inspect
import json
import ssl
import time
import weakref
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from contextvars import Context
from copy import deepcopy
from dataclasses import replace
from functools import partial
from typing import Any
from urllib.request import getproxies

import httpx
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.register import (
    provider_cls_map,
    register_provider_adapter,
)
from astrbot.core.provider.sources.openai_responses_source import (
    ProviderOpenAIResponses,
)
from astrbot.core.provider.sources.request_retry import (
    REQUEST_RETRY_ATTEMPTS,
    REQUEST_RETRY_WAIT_MAX_S,
    retry_provider_request,
)
from astrbot.core.utils.config_number import coerce_int_config
from openai import APIConnectionError, APIError, AsyncStream

from . import (
    astrbot_image_bridge,
    bot_citations,
    codex_request,
    effort,
    image_generation,
    image_input,
    media_input,
    messages,
    oauth,
    runtime,
    scoped_search,
    video_input,
)
from . import usage as usage_service
from .codex_search import track_web_search
from .codex_socket import (
    ContinuationMiss,
    SocketPool,
    SocketRoute,
    SocketStatusError,
    UnsupportedSocketRequest,
    tls_context,
)
from .codex_stream import (
    CodexStreamMixin,
    EmptyImageFollowupError,
    StreamInterrupted,
    has_hosted_output,
)
from .continuation import digest
from .credential_store import (
    DIRECT_PROXY,
    CredentialCooldownError,
    CredentialError,
    CredentialPersistenceError,
    CredentialRefreshError,
    CredentialSchemaError,
    CredentialSnapshot,
    CredentialsNotConfiguredError,
    CredentialSourceError,
    ProviderDisabledError,
    ReauthenticationRequiredError,
    ServiceTierUnsupportedError,
    parse_credentials,
)
from .local_codex import login_tag
from .oauth import (
    CODEX_BASE,
    CODEX_FALLBACK_MODELS,
    DEFAULT_ORIGINATOR,
    CredentialExpiredError,
)
from .provider_registry import LOCAL
from .provider_routing import (
    ROUTING_TIMEOUT_SECONDS,
    SOURCE_ATTEMPTS,
    RequestBudget,
    RoutingBudgetError,
    RoutingExhaustedError,
)
from .source_editor import HookCompatibilityError
from .transport_pool import TransportPool, TransportRetired

try:
    from astrbot.core.provider.sources.chat_request import chat_request
except ModuleNotFoundError as exc:
    if exc.name != "astrbot.core.provider.sources.chat_request":
        raise
    chat_request = None

_RETRY_PRIVACY = (
    {"log_error_details": False}
    if "log_error_details" in inspect.signature(retry_provider_request).parameters
    else {}
)


class _CodexSSEStream[T](AsyncStream[T]):
    """Let HTTPX reach EOF even when a completed response ends in [DONE]."""

    draining = False
    _frame: Any = None

    async def _iter_events(self):
        # The SDK stops at [DONE] and closes a still-chunked HTTP response.
        # Once the consumer has its terminal event, discard remaining frames
        # inside the same bounded read instead of decoding them as responses.
        async for frame in super()._iter_events():
            if not self.draining:
                self._frame = frame
                yield frame
                self._frame = None

    def error_event(self) -> dict | None:
        # A top-level error makes the SDK raise before yielding. APIError.body
        # omits sibling fields, so re-read just that suspended error frame.
        if self._frame is None:
            return None
        with suppress(ValueError):
            event = self._frame.json()
            if isinstance(event, dict) and event.get("error"):
                return event
        return None


async def _drain_sse(stream: AsyncStream) -> None:
    """Finish a successful SSE response while its HTTP connection can be reused."""
    response = stream.response
    if response.http_version in ("HTTP/1.0", "HTTP/1.1") and any(
        token.lower() == "close"
        for token in response.headers.get_list("connection", split_commas=True)
    ):
        return
    if isinstance(stream, _CodexSSEStream):
        stream.draining = True
    with suppress(Exception):
        async with asyncio.timeout(0.1):
            async for _ in stream:
                pass


async def _finish_sse(stream: Any, *, completed: bool) -> None:
    """Preserve cancellation across both the SDK drain and explicit close."""
    task = asyncio.current_task()
    pending = task.cancelling() if task else 0
    try:
        if completed and isinstance(stream, AsyncStream):
            await _drain_sse(stream)
    finally:
        # Teardown must not replace a completed answer or the original error.
        with suppress(httpx.TransportError, OSError):
            await stream.close()
    # The SDK closes the response in a finally block. A close error there can
    # replace CancelledError. The timeout has removed its own cancellation by
    # this point, so only propagate a new cancellation from the caller.
    if task and task.cancelling() > pending:
        raise asyncio.CancelledError


def _session_scope(session_id: Any, conversation_id: Any) -> bytes | None:
    """A cache key (possibly user configured) is never a session credential."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if conversation_id is not None and not isinstance(conversation_id, str):
        return None
    event = bot_citations.event_context.get()
    if event is None:
        try:
            from astrbot.core.platform.astr_message_event import current_message_event
        except ImportError:
            pass
        else:
            event = current_message_event.get()
    sender = origin = None
    if event is not None:
        try:
            sender = event.get_sender_id()
            origin = event.unified_msg_origin
        except (AttributeError, TypeError):
            return None
        if not all(
            isinstance(value, str) and value.strip() for value in (origin, sender)
        ):
            return None
    return digest([session_id, conversation_id, origin, sender])


def _release_collected_owner(
    loop: asyncio.AbstractEventLoop, pool: TransportPool, owner: object
) -> None:
    # GC can run on a worker thread. Only mutate the registry on its own loop.
    try:
        loop.call_soon_threadsafe(pool.drop_owner, owner, context=Context())
    except RuntimeError:
        # The owning event loop has already shut down.
        return


def _same_login(left: CredentialSnapshot, right: CredentialSnapshot) -> bool:
    return left.source_id == right.source_id and left.login_fields == right.login_fields


def _httpx_module():
    try:
        from openai import _base_client
    except ImportError:
        return httpx
    return getattr(_base_client, "httpx", httpx)


_UNSENT_DELAYS = (0.25, 1.0)


class _RetryUnsent(RuntimeError):
    """Leave the framework retry loop and re-enter through the budget guard."""


class _UnsentConnectError(httpx.ConnectError):
    """Confirmed pre-send connection failure."""


class _UnsentConnectTimeout(httpx.ConnectTimeout):
    """Confirmed pre-send timeout."""


class _ConnectTrace:
    """Require a failed dial or handshake on this exact HTTP attempt."""

    def __init__(self, previous):
        self.previous = previous
        self.connecting = None
        self.failed = None
        self.sending = False

    def check_failure(self, exc, request):
        if self.sending or self.failed is None or exc.__cause__ is not self.failed:
            raise httpx.WriteError(
                "Uncertain Codex request delivery", request=request
            ) from exc
        if isinstance(self.failed.__cause__, ssl.SSLCertVerificationError):
            return
        error = (
            _UnsentConnectTimeout
            if isinstance(exc, httpx.ConnectTimeout)
            else _UnsentConnectError
        )
        raise error(str(exc), request=request) from exc

    async def __call__(self, name, info):
        phase, _, event = name.rpartition(".")
        if phase in (
            "connection.connect_tcp",
            "connection.start_tls",
            "proxy.start_tls",
        ):
            self.failed = None
            if event == "started":
                self.connecting = phase
            else:
                if event == "failed" and self.connecting == phase:
                    self.failed = info.get("exception")
                self.connecting = None
        # A proxy CONNECT is not the upstream POST.
        elif (
            ".send_request_" in phase
            and event == "started"
            and getattr(info.get("request"), "method", None) != b"CONNECT"
        ):
            self.sending = True
        if self.previous is not None:
            await self.previous(name, info)


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """Forward only the wire request, never the owner's cookies or headers."""

    def __init__(self, router: httpx.AsyncClient) -> None:
        # Retain HTTPX's own proxy and NO_PROXY selection without replacing
        # private pool fields. The registry alone closes the owning client.
        self._select = router._transport_for_url

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._select(request.url)
        if (
            type(transport) is not httpx.AsyncHTTPTransport
            or request.method != "POST"
            or not request.url.path.endswith("/responses")
        ):
            return await transport.handle_async_request(request)
        progress = _ConnectTrace(request.extensions.get("trace"))
        request.extensions["trace"] = progress
        try:
            return await transport.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            progress.check_failure(exc, request)
            raise
        finally:
            if progress.previous is None:
                request.extensions.pop("trace", None)
            else:
                request.extensions["trace"] = progress.previous


def _borrow_http_client(router: httpx.AsyncClient) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_BorrowedTransport(router), trust_env=False)


def _clone_request_payload(payloads: dict[str, Any]) -> dict[str, Any]:
    """Copy only top-level request containers that Codex shaping mutates."""
    cloned = dict(payloads)
    for key in ("input", "tools", "include"):
        value = cloned.get(key)
        if isinstance(value, list):
            cloned[key] = list(value)
    reasoning = cloned.get("reasoning")
    if isinstance(reasoning, dict):
        cloned["reasoning"] = dict(reasoning)
    return cloned


def _attempt_limit(request_max_retries: int | None) -> int:
    """Resolve AstrBot's request attempt setting, warning only when it is set."""
    return coerce_int_config(
        request_max_retries,
        default=REQUEST_RETRY_ATTEMPTS,
        min_value=1,
        field_name="request_max_retries",
        source="OpenAI Codex",
        warn=request_max_retries is not None,
    )


def _localize_provider_error(
    exc: BaseException, *, lang: str | None = None
) -> str | None:
    """Translate user-facing credential errors at the chat boundary."""
    if not isinstance(exc, CredentialError):
        return None
    if isinstance(exc, HookCompatibilityError):
        return messages.text("usage.incompatible", lang=lang)
    if isinstance(exc, ServiceTierUnsupportedError):
        return messages.format_service_tier_unsupported(
            exc.account_name, exc.model, exc.service_tier, lang=lang
        )
    if isinstance(exc, RoutingExhaustedError):
        return messages.format_routing_exhausted(exc.reason, exc.failures, lang=lang)
    if isinstance(exc, ProviderDisabledError):
        return messages.text("provider.disabled", lang=lang)
    if isinstance(exc, CredentialsNotConfiguredError):
        return messages.text("provider.not_logged_in", lang=lang)
    if isinstance(exc, CredentialCooldownError):
        return messages.format_cooldown(exc.cooldown_until, lang=lang)
    if isinstance(exc, ReauthenticationRequiredError):
        key = (
            "provider.local_reauth_required"
            if exc.credential_origin == LOCAL
            else "provider.reauth_required"
        )
        return messages.text(key, lang=lang)
    if isinstance(exc, CredentialSchemaError):
        return messages.text("usage.unsupported", lang=lang)
    if isinstance(exc, CredentialRefreshError):
        return messages.text("provider.refresh_failed", lang=lang)
    if isinstance(exc, CredentialPersistenceError):
        return messages.text("provider.save_failed", lang=lang)
    return messages.text("provider.source_error", lang=lang)


def _register_subscription_adapter(cls: type) -> type:
    """Register the provider once and refresh its class on plugin reload.

    AstrBot keeps ``provider_cls_map`` when a plugin module is reloaded. Avoiding
    duplicate registration is necessary, but the metadata must still point to the
    newly imported class or provider instances will continue using stale code.
    The plugin creates its own source, so no manual-add template is published.
    """
    if runtime.PROVIDER_TYPE not in provider_cls_map:
        register_provider_adapter(
            runtime.PROVIDER_TYPE,
            "OpenAI 订阅登录 (Codex OAuth) Provider",
            provider_display_name="OpenAI Subscribe",
        )(cls)
    metadata = provider_cls_map[runtime.PROVIDER_TYPE]
    metadata.cls_type = cls
    metadata.default_config_tmpl = None
    return cls


@_register_subscription_adapter
class ProviderOpenAICodex(CodexStreamMixin, ProviderOpenAIResponses):
    """ChatGPT subscription provider backed by the Codex OAuth flow.

    The key field holds a credential JSON blob:
    ``{"access_token", "refresh_token", "expires", "account_id"}``
    """

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        # The dashboard passes its shared source config when listing models.
        # Keep client placeholders and SDK mutations out of the credential store.
        provider_config = deepcopy(
            {
                key: value
                for key, value in provider_config.items()
                if key not in {"oauth_accounts", "oauth_routing", "oauth_gateway"}
            }
        )
        raw_key = provider_config.get("key")
        try:
            bootstrap_creds = parse_credentials(raw_key)
        except CredentialSchemaError:
            bootstrap_creds = {}
        self._bootstrap_access_token = str(
            bootstrap_creds.get("access_token", "") or ""
        )
        source_id = provider_config.get("provider_source_id")
        if not source_id and runtime._config_mgr is not None:
            sources = runtime._config_mgr.default_conf.get("provider_sources", [])
            source_id = next(
                (
                    s["id"]
                    for s in sources
                    if s.get("id") == provider_config.get("id")
                    and s.get("type") == runtime.PROVIDER_TYPE
                ),
                None,
            )
        self._source_id = str(source_id or runtime.PROVIDER_TYPE)
        originator = str(provider_config.get("originator", DEFAULT_ORIGINATOR))
        user_agent = oauth.resolve_user_agent(provider_config.get("user_agent"))
        raw_headers = provider_config.get("custom_headers")
        self._static_headers = (
            {
                str(key): str(value)
                for key, value in raw_headers.items()
                if isinstance(key, str)
            }
            if isinstance(raw_headers, dict)
            else {}
        )
        for header_name in list(self._static_headers):
            if header_name.lower() == "chatgpt-account-id":
                self._static_headers.pop(header_name)
        self._static_headers.setdefault("originator", originator)
        self._static_headers.setdefault("OpenAI-Beta", "responses=experimental")
        self._static_headers.setdefault("User-Agent", user_agent)
        provider_config["api_base"] = CODEX_BASE
        provider_config["key"] = "openai-oauth-request-scoped"
        provider_config["custom_headers"] = dict(self._static_headers)

        super().__init__(provider_config, provider_settings)
        self.api_keys = [self._bootstrap_access_token]
        self.chosen_api_key = self._bootstrap_access_token
        self.set_model(provider_config.get("model", "gpt-5.4-mini"))

    def get_keys(self) -> list[str]:
        return [self._bootstrap_access_token]

    @property
    def _transport_pool(self) -> TransportPool:
        pool = self.__dict__.get("_transports")
        if pool is None:
            pool = self.__dict__["_transports"] = TransportPool()
        return pool

    @property
    def _http_owner(self) -> object:
        # The registry must not keep the Provider or its credentials alive.
        return self.__dict__.setdefault("_owner_token", object())

    @property
    def _socket_pool(self) -> SocketPool:
        pool = self.__dict__.get("_sockets")
        if pool is None:
            pool = self.__dict__["_sockets"] = SocketPool()
            self.__dict__["_socket_finalizer"] = weakref.finalize(
                self, pool.schedule_close
            )
        return pool

    @property
    def _image_cache(self) -> image_input.ImageResizeCache:
        cache = self.__dict__.get("_resized_images")
        if cache is None:
            cache = self.__dict__["_resized_images"] = image_input.ImageResizeCache()
        return cache

    def _can_share_catalog_http(self) -> bool:
        factory = getattr(
            self._create_http_client, "__func__", self._create_http_client
        )
        return (
            not getattr(self, "_terminated", False)
            and factory is ProviderOpenAICodex._default_http_factory
            and oauth.create_proxy_client is oauth._default_proxy_client
        )

    def _create_http_client(self, provider_config: dict) -> httpx.AsyncClient:
        # AstrBot builds the SDK template before an account is selected. Avoid
        # parsing unrelated proxy settings here. source_transport passes a fresh
        # config with the effective route for every actual client.
        proxy = (
            DIRECT_PROXY
            if provider_config is self.provider_config
            else provider_config.get("proxy")
        )
        module = _httpx_module()
        return module.AsyncClient(
            **oauth.http_proxy_options(proxy),
            verify=tls_context(),
            http2=False,
            limits=module.Limits(
                max_connections=100, max_keepalive_connections=20, keepalive_expiry=60
            ),
        )

    # Keep the original method identity even when an extension replaces
    # _create_http_client on the class rather than an individual instance.
    _default_http_factory = _create_http_client

    @staticmethod
    async def _create_sse(
        client: Any,
        body: dict,
        headers: dict,
        *,
        stream_cls: type[AsyncStream] = _CodexSSEStream[object],
    ) -> AsyncStream:
        # Use the SDK's SSE framing, error mapping and transport. The common
        # consumer already reads dictionaries, so avoid constructing hundreds
        # of generated event models when the server flushes a burst of deltas.
        return await client.post(
            "/responses",
            cast_to=object,
            body=body,
            options={"headers": headers},
            stream=True,
            stream_cls=stream_cls,
        )

    async def terminate(self) -> None:
        self._terminated = True
        for name in ("_http_finalizer", "_socket_finalizer"):
            finalizer = self.__dict__.pop(name, None)
            if finalizer is not None:
                finalizer.detach()
        cache = self.__dict__.get("_resized_images")
        if cache is not None:
            cache.clear()
        async with AsyncExitStack() as closing:
            closing.push_async_callback(super().terminate)
            closing.push_async_callback(self._transport_pool.release, self._http_owner)
            if sockets := self.__dict__.get("_sockets"):
                closing.push_async_callback(sockets.close)

    def get_current_key(self) -> str:
        return self._bootstrap_access_token

    @property
    def _source_id(self) -> str:
        legacy = getattr(self, "_legacy_source_id", runtime.PROVIDER_TYPE)
        try:
            registry = runtime.get_coordinator().providers
        except CredentialError:
            return legacy
        return registry.resolve_model(
            getattr(self, "provider_config", {}).get("id"), legacy
        )

    @_source_id.setter
    def _source_id(self, value: str) -> None:
        self._legacy_source_id = value

    def set_key(self, key: str) -> None:
        try:
            creds = parse_credentials(key)
        except CredentialSchemaError:
            creds = {}
        self._bootstrap_access_token = str(creds.get("access_token", "") or "")
        self.api_keys = [self._bootstrap_access_token]
        self.chosen_api_key = self._bootstrap_access_token

    @asynccontextmanager
    async def _source_client(self, snapshot: CredentialSnapshot):
        """Build a request client on the selected source's own transport."""
        async with self.source_transport(snapshot) as (transport, headers):
            yield self.client.with_options(
                # The plugin owns retries, cooldowns and the cross-provider budget.
                max_retries=0,
                api_key=snapshot.access_token,
                set_default_headers=headers,
                http_client=transport,
            )

    async def _bind_http_pool(self, coordinator, snapshot: CredentialSnapshot) -> bool:
        registry = getattr(coordinator, "http_transports", None)
        if not isinstance(registry, TransportPool):
            registry = None
        factory = getattr(
            self._create_http_client, "__func__", self._create_http_client
        )
        shared = (
            registry is not None
            and factory is ProviderOpenAICodex._default_http_factory
            and _httpx_module() is httpx
            and callable(getattr(httpx.AsyncClient, "_transport_for_url", None))
        )
        loop = asyncio.get_running_loop()
        setup = (registry, factory, shared, id(coordinator), loop)
        previous = None
        old_sockets = None
        if getattr(self, "_http_setup", None) != setup:
            previous = self.__dict__.get("_transports")
            prior_finalizer = self.__dict__.pop("_http_finalizer", None)
            if prior_finalizer is not None:
                prior_finalizer.detach()
            if previous is not None and getattr(self, "_http_setup", None) is not None:
                old_sockets = self.__dict__.pop("_sockets", None)
                if old_sockets is not None:
                    self.__dict__.pop("_socket_finalizer").detach()
            self._http_setup = setup
            pool = registry or TransportPool()
            self._transports = pool
            self.__dict__["_http_finalizer"] = weakref.finalize(
                self,
                _release_collected_owner,
                loop,
                pool,
                self._http_owner,
            )
        if previous is not None:
            async with AsyncExitStack() as closing:
                if old_sockets is not None:
                    closing.push_async_callback(old_sockets.close)
                closing.push_async_callback(previous.release, self._http_owner)
            if (
                self._http_setup != setup
                or getattr(self, "_terminated", False)
                or runtime.get_coordinator() is not coordinator
            ):
                raise CredentialSourceError("The Provider changed during acquisition.")
        if hasattr(coordinator, "providers") and hasattr(coordinator, "read_snapshot"):
            coordinator.providers.ensure_enabled(snapshot.source_id)
            if not snapshot.access_token or not _same_login(
                coordinator.read_snapshot(snapshot.source_id), snapshot
            ):
                raise CredentialSourceError(
                    "The Provider login changed before dispatch."
                )
        return shared

    def _http_fingerprint(self, snapshot: CredentialSnapshot, proxy: str):
        env = {} if proxy else getproxies()
        route = digest(
            [
                login_tag(snapshot).hex(),
                proxy,
                str(self.client.base_url),
                *(env.get(k) for k in ("http", "https", "all", "no")),
            ]
        )
        return route, tls_context(), asyncio.get_running_loop()

    @asynccontextmanager
    async def source_transport(self, snapshot: CredentialSnapshot):
        """Lease the selected source's transport and request headers."""
        if getattr(self, "_terminated", False):
            raise CredentialSourceError("The Provider is no longer active.")
        coordinator = runtime.get_coordinator()
        shared = await self._bind_http_pool(coordinator, snapshot)
        source = coordinator.source(snapshot.source_id)
        settings = coordinator.source_settings(snapshot.source_id)
        # Model headers remain useful on the preferred source. Never carry another
        # source's headers or proxy into a fallback account.
        raw = source.get("custom_headers", {})
        if coordinator.providers.gateway() is not None:
            # Resolve saved model headers separately from source headers inherited
            # when this instance was constructed, before an account switch.
            model_id = self.provider_config.get("id")
            model = next(
                (
                    m
                    for m in coordinator.config().get("provider", [])
                    if m.get("id") == model_id
                ),
                {},
            )
            gateway_headers = coordinator.providers.gateway().get("custom_headers", {})
            raw = {
                **(raw if isinstance(raw, dict) else {}),
                **(gateway_headers if isinstance(gateway_headers, dict) else {}),
            }
            model_headers = model.get("custom_headers")
            if snapshot.source_id == self._source_id and isinstance(
                model_headers, dict
            ):
                raw.update(model_headers)
        elif snapshot.source_id == self._source_id:
            raw = self._static_headers
        headers = (
            {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        )
        reserved = {
            "authorization",
            "chatgpt-account-id",
            "originator",
            "user-agent",
            "version",
        }
        headers = {k: v for k, v in headers.items() if k.lower() not in reserved}
        user_agent = oauth.resolve_user_agent(settings["user_agent"])
        headers.update(
            {
                "originator": settings["originator"] or DEFAULT_ORIGINATOR,
                "User-Agent": user_agent,
                "version": oauth.client_version_header(user_agent),
                "OpenAI-Beta": "responses=experimental",
            }
        )
        if snapshot.account_id:
            headers["chatgpt-account-id"] = snapshot.account_id
        proxy = settings["proxy"]
        tag = login_tag(snapshot)
        # An HTTP-only provider needs no WebSocket pool or proxy lookup.
        if sockets := self.__dict__.get("_sockets"):
            sockets.invalidate(snapshot.source_id, keep_tag=tag)
        try:
            async with self._transport_pool.lease(
                snapshot.source_id,
                self._http_fingerprint(snapshot, proxy),
                lambda: self._create_http_client(
                    {**self.provider_config, "proxy": proxy}
                ),
                owner=self._http_owner,
                borrow=_borrow_http_client if shared else None,
                tag=tag,
            ) as transport:
                if getattr(self, "_terminated", False):
                    raise CredentialSourceError("The Provider is no longer active.")
                yield transport, headers
        except TransportRetired as exc:
            raise CredentialSourceError("The Provider transport was retired.") from exc

    @asynccontextmanager
    async def post_for_chat_account(
        self,
        account: image_generation.ChatAccount,
        path: str,
        body: dict,
        *,
        timeout: float,
        extra_headers: Callable[[], dict[str, str]] | None = None,
    ):
        """Keep tool dispatch and its one auth retry on the serving login."""
        coordinator = runtime.get_coordinator()

        def validate(snapshot: CredentialSnapshot) -> None:
            if image_generation.account_identity(snapshot) != account.identity:
                raise CredentialSourceError("The chat account changed.")

        for refresh in (False, True):
            validate(coordinator.ensure_inference_available(account.source_id))
            snapshot = await coordinator.get_snapshot(
                account.source_id, force_refresh=refresh, validate_snapshot=validate
            )
            validate(snapshot)
            async with self.source_transport(snapshot) as (transport, source_headers):
                current = coordinator.ensure_inference_available(account.source_id)
                validate(current)
                if not _same_login(current, snapshot):
                    raise CredentialSourceError("The chat credentials changed.")
                request_headers = httpx.Headers(source_headers)
                request_headers.update(
                    {
                        "Authorization": f"Bearer {snapshot.access_token}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                        **(extra_headers() if extra_headers else {}),
                    }
                )
                async with transport.stream(
                    "POST",
                    f"{CODEX_BASE}/{path}",
                    json=body,
                    headers=request_headers,
                    follow_redirects=False,
                    timeout=timeout,
                ) as response:
                    if response.status_code != 401:
                        yield response
                        return
                    if refresh:
                        coordinator.mark_reauthentication(snapshot)
                        raise ReauthenticationRequiredError(
                            "Sign in to this Provider again.",
                            credential_origin=snapshot.credential_origin,
                        )

    async def _resolve_audio_part(self, audio_ref: str) -> dict | None:
        # The runner already captured inline audio. Replaying history should not
        # transcode the same clip again on every tool step.
        if url := media_input.audio_url({"audio_url": audio_ref}):
            return {"type": "input_audio", "audio_url": url}
        return await super()._resolve_audio_part(audio_ref)

    def _convert_chat_messages_to_response_input(
        self, messages: list[dict], *, replay_origin: str | None = None
    ) -> list[dict]:
        """Shape replayed history for a backend that stores nothing.

        Stored item IDs and message statuses refer to state the backend never
        kept, and a reasoning item can only be replayed with its encrypted
        content. The backend also rejects role "system" in input; "developer"
        carries the same meaning.
        """
        convert = super()._convert_chat_messages_to_response_input
        if replay_origin is not None:
            convert = partial(convert, replay_origin=replay_origin)
        items = media_input.convert_messages(messages, convert)
        image_input.restore_original_detail(messages, items)
        return codex_request.shape_replayed_input(items)

    def _socket_route(self, snapshot: CredentialSnapshot, **options) -> SocketRoute:
        coordinator = runtime.get_coordinator()
        route = SocketRoute.create(
            source=snapshot.source_id,
            token=snapshot.access_token,
            proxy=coordinator.source_settings(snapshot.source_id)["proxy"],
            tag=login_tag(snapshot),
            **options,
        )
        pool = self._socket_pool
        if hasattr(coordinator, "register_socket_pool"):
            coordinator.register_socket_pool(pool)
        pool.bind(route.source, route.owner, tag=route.tag)
        return route

    async def _query_stream(
        self,
        request_client: Any,
        payloads: dict,
        tools,
        *,
        request_max_retries: int | None = None,
        conversation_id: str | None = None,
        session_effort: str | None = None,
        service_tier: str | None = None,
        reply_language: str | None = None,
        before_attempt: Callable[[], None] | None = None,
        budget: RequestBudget | None = None,
        validate: Callable[[], None] | None = None,
        snapshot: CredentialSnapshot | None = None,
        session_scope: bytes | None = None,
        on_stream_open: Callable[[], None] | None = None,
        on_rate_limits: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        """Stream one request shaped for the Codex backend, retrying only
        temporary failures that happen before any output. The final response is
        built by ``CodexStreamMixin`` from the stream's completed output items."""
        payloads = _clone_request_payload(payloads)
        image_only_completion = image_generation.delivered_image_only(payloads["input"])
        extra_body: dict[str, Any] = {}
        custom_extra_body = self.provider_config.get("custom_extra_body", {})
        if isinstance(custom_extra_body, dict):
            extra_body.update(deepcopy(custom_extra_body))

        native_search = runtime.native_web_search_enabled()
        if tools:
            functions = [
                {"type": "function", **tool["function"]}
                for tool in tools.openai_schema()
                if native_search or tool["function"]["name"] != scoped_search.TOOL_NAME
            ]
            if functions:
                payloads["tools"] = functions
                payloads.setdefault("tool_choice", "auto")

        if native_search:
            configured_tools = extra_body.pop("tools", payloads.get("tools")) or []
            choice = payloads.get("tool_choice", "auto")
            configured_choice = extra_body.pop("tool_choice", "auto")
            if choice == "auto":
                choice = configured_choice
            automatic = choice == "auto"
            configured_tools = scoped_search.request_tools(
                configured_tools, automatic=automatic
            )
            if automatic and (
                guidance := scoped_search.routing_instructions(configured_tools)
            ):
                instructions = extra_body.pop(
                    "instructions", payloads.get("instructions")
                )
                payloads["instructions"] = "\n\n".join(
                    filter(None, [instructions, guidance])
                )
            payloads["tools"] = configured_tools
            payloads["tool_choice"] = choice if configured_tools else "none"

        codex_request.prepend_cacheable_instructions(
            self._effective_model(payloads), payloads, extra_body
        )
        choice = extra_body.get("tool_choice", payloads.get("tool_choice"))
        bot = bot_citations.for_request(
            [] if choice == "none" else extra_body.get("tools", payloads.get("tools"))
        )
        for key in list(payloads):
            if key not in self.default_params:
                extra_body[key] = payloads.pop(key)

        codex_request.drop_unsupported_params(payloads, extra_body)
        codex_request.apply_service_tier(payloads, extra_body, service_tier)
        codex_request.default_tool_strict(payloads, extra_body)
        effective_session_effort = effort.normalize_effort(session_effort)
        supported = oauth.supported_efforts(payloads.get("model"))
        if (
            effective_session_effort
            and supported is not None
            and effective_session_effort not in supported
        ):
            logger.warning(
                "OpenAI Codex model %s does not support reasoning effort %s; "
                "using the model setting.",
                payloads.get("model"),
                effective_session_effort,
            )
            effective_session_effort = None
        if effective_session_effort:
            existing_reasoning = extra_body.get("reasoning")
            reasoning = (
                dict(existing_reasoning) if isinstance(existing_reasoning, dict) else {}
            )
            reasoning["effort"] = effective_session_effort
            extra_body["reasoning"] = reasoning
            extra_body.pop("reasoning_effort", None)
        else:
            reasoning_effort = extra_body.pop("reasoning_effort", None)
            if reasoning_effort is not None and "reasoning" not in extra_body:
                extra_body["reasoning"] = {"effort": reasoning_effort}
        codex_request.request_reasoning_state(payloads, extra_body)
        if (
            native_search
            and any(t.get("type") == "web_search" for t in payloads["tools"])
            and any(
                self._source_observer(tools, t["name"])
                for t in payloads["tools"]
                if t.get("type") == "function" and t.get("name")
            )
        ):
            include = list(extra_body.get("include") or ())
            if "web_search_call.action.sources" not in include:
                include.append("web_search_call.action.sources")
            extra_body["include"] = include
        extra_body.pop("previous_response_id", None)
        extra_body.pop("conversation", None)
        extra_body.pop("store", None)
        payloads.pop("previous_response_id", None)
        payloads.pop("conversation", None)
        payloads["store"] = False

        # Scope reasoning to the actual request, including model overrides.
        # Older AstrBot releases have neither the resolver nor the parser keyword.
        get_origin = getattr(self, "get_replay_origin", None)
        replay_origin = (
            get_origin(model=payloads.get("model"), extra_body=extra_body)
            if get_origin is not None
            else None
        )

        # The backend finds a conversation's cached prompt by Codex's session
        # headers rather than by the body's key alone.
        cache_key = extra_body.get("prompt_cache_key") or payloads.get(
            "prompt_cache_key"
        )
        session_headers = codex_request.session_headers(cache_key)
        body = {**payloads, **extra_body, "stream": True, "store": False}

        max_attempts = _attempt_limit(request_max_retries)
        attempts = 0
        emitted_response = False

        route = None
        mode, incremental = runtime.transport_settings()
        if snapshot is not None and mode != "http_sse":
            if validate is not None:
                validate()
            route = self._socket_route(
                snapshot,
                session=session_scope,
                model=self._effective_model(payloads),
                headers={**request_client.default_headers, **session_headers},
                timeout=self.timeout,
                auto=mode == "auto",
                incremental=incremental,
            )

        @asynccontextmanager
        async def open_stream():
            if route is not None:
                async with self._socket_pool.stream(
                    route, body, validate, budget
                ) as events:
                    if events is not None:
                        yield events
                        return
                if validate:
                    validate()
            try:
                stream = await self._create_sse(
                    request_client, dict(body), session_headers
                )
            except asyncio.CancelledError:
                # Preserve external cancellation. Only our own startup deadline
                # translates this into an ambiguous delivery.
                if budget is not None:
                    budget.cancelled_during_send = True
                raise
            except (APIConnectionError, httpx.TransportError, OSError) as exc:
                cause = exc.__cause__ if isinstance(exc, APIConnectionError) else exc
                if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
                    if (
                        mode == "http_sse"
                        and attempts < max_attempts
                        and attempts <= len(_UNSENT_DELAYS)
                        and isinstance(
                            cause, (_UnsentConnectError, _UnsentConnectTimeout)
                        )
                    ):
                        raise _RetryUnsent from None
                    raise
                if isinstance(cause, httpx.PoolTimeout):
                    raise
                # No response headers does not imply the server saw no POST.
                raise StreamInterrupted("Codex request delivery uncertain.") from None
            reader = asyncio.current_task()
            pending = reader.cancelling() if reader else 0
            completed = False
            try:
                yield stream
                completed = True
            except (json.JSONDecodeError, UnicodeDecodeError, httpx.DecodingError):
                raise StreamInterrupted("Invalid Codex SSE frame.") from None
            except (APIError, httpx.TransportError, OSError) as exc:
                # The SDK's internal close runs before control reaches our
                # teardown. It can mask a cancellation or an API rejection.
                # Consecutive calls to anext() may run in different tasks.
                if (
                    reader
                    and reader is asyncio.current_task()
                    and reader.cancelling() > pending
                ):
                    raise asyncio.CancelledError from None
                # HTTPX marks the response closed before awaiting the transport.
                # Its aclose() may surface an OS or transport error directly.
                masked = (
                    exc.__context__
                    if isinstance(exc, (httpx.TransportError, OSError))
                    and isinstance(stream, AsyncStream)
                    and stream.response.is_closed
                    else None
                )
                if isinstance(masked, asyncio.CancelledError):
                    raise masked from None
                api_error = (
                    exc
                    if isinstance(exc, APIError)
                    else masked
                    if isinstance(masked, APIError)
                    else None
                )
                if api_error is not None and isinstance(stream, _CodexSSEStream):
                    event = stream.error_event()
                    if event is not None:
                        response = event.get("response")
                        hosted = isinstance(response, dict) and has_hosted_output(
                            response.get("output")
                        )
                        if hosted:
                            mark_exposed()
                        if hosted or any(
                            event.get(k) is not None
                            for k in ("status", "status_code", "code", "param")
                        ):
                            raise self._stream_failure(event, response) from None
                if isinstance(masked, APIError):
                    raise masked from None
                if isinstance(exc, (httpx.TransportError, OSError, APIConnectionError)):
                    raise StreamInterrupted("Codex stream disconnected.") from None
                raise
            finally:
                await _finish_sse(stream, completed=completed)

        async def open_attempt(stack: AsyncExitStack):
            nonlocal attempts
            if before_attempt is not None:
                before_attempt()
            attempts += 1
            if chat_request is None:
                return await stack.enter_async_context(open_stream()), None
            # Credential checks and the shared retry budget belong to the plugin.
            return await stack.enter_async_context(
                chat_request(
                    self,
                    "OpenAI Codex",
                    extra_body.get("model")
                    or payloads.get("model")
                    or self.get_model(),
                    open_stream,
                    conversation_id=conversation_id,
                    max_attempts=1,
                )
            )

        while attempts < max_attempts:
            consuming = False
            exposed = False

            def mark_exposed() -> None:
                nonlocal exposed
                exposed = True

            try:
                async with AsyncExitStack() as stack:
                    stream, attempt = await retry_provider_request(
                        "OpenAI Responses",
                        lambda: open_attempt(stack),
                        retry_rate_limits=False,
                        max_attempts=max_attempts - attempts,
                        **_RETRY_PRIVACY,
                    )
                    if on_rate_limits is not None:
                        headers = getattr(
                            getattr(stream, "response", None), "headers", None
                        )
                        if headers is not None:
                            windows = oauth.parse_rate_limit_headers(headers)
                            if windows:
                                on_rate_limits(windows)
                    if on_stream_open is not None:
                        on_stream_open()
                    consuming = True
                    async with (
                        track_web_search(stream, self._field, reply_language) as events,
                        aclosing(
                            self._consume_stream(
                                events,
                                tools,
                                replay_origin=replay_origin,
                                reply_language=reply_language,
                                on_rate_limits=on_rate_limits,
                                attempt=attempt,
                                bot=bot,
                                image_only_completion=image_only_completion,
                                on_exposed=mark_exposed,
                            )
                        ) as responses,
                    ):
                        async for response in responses:
                            emitted_response = True
                            if not response.is_chunk:
                                break
                            yield response
                        else:
                            return
                    consuming = False
                # The agent closes the iterator as soon as it receives the final response.
                yield response
                return
            except _RetryUnsent:
                await asyncio.sleep(_UNSENT_DELAYS[attempts - 1])
                continue
            except Exception as exc:
                if (
                    isinstance(exc, SocketStatusError)
                    and exc.headers is not None
                    and on_rate_limits is not None
                ):
                    windows = oauth.parse_rate_limit_headers(exc.headers)
                    if windows:
                        on_rate_limits(windows)
                # Empty image follow-ups can be retried even after reasoning chunks.
                if exposed and (
                    not emitted_response or isinstance(exc, EmptyImageFollowupError)
                ):
                    # A hosted action or a delivered preview forbids replay.
                    # Still retire an exhausted account for future requests.
                    if (
                        snapshot is not None
                        and oauth.classify_codex_error(exc) == "usage_limit"
                    ):
                        try:
                            await self._subscription_cooldown_error(snapshot, exc)
                        except Exception as cooldown_exc:  # noqa: BLE001 - preserve the no-replay boundary
                            logger.warning(
                                "Could not record the interrupted stream's quota limit: %s",
                                oauth.safe_error_summary(cooldown_exc),
                            )
                    raise StreamInterrupted(
                        "Codex stream interrupted after output."
                    ) from None
                if not emitted_response and attempts < max_attempts and route:
                    # Only an explicit pre-generation rejection makes a second
                    # send safe. The original socket was discarded on error.
                    if isinstance(exc, ContinuationMiss):
                        route = replace(route, incremental=False)
                        continue
                    if route.auto and isinstance(exc, UnsupportedSocketRequest):
                        route = None
                        continue
                if (
                    not consuming
                    or emitted_response
                    or attempts >= max_attempts
                    or oauth.classify_codex_error(exc) != "temporary"
                ):
                    raise
                failure = oauth.safe_error_summary(exc)

            delay = min(2 ** min(attempts - 1, 5), REQUEST_RETRY_WAIT_MAX_S)
            logger.warning(
                "OpenAI Codex stream failed before output: %s; retrying (%s/%s) in %ss.",
                failure,
                attempts + 1,
                max_attempts,
                delay,
            )
            await asyncio.sleep(delay)

    async def _fetch_models_for_snapshot(
        self, snapshot: CredentialSnapshot, settings: dict[str, str]
    ) -> list[str]:
        originator = settings["originator"] or DEFAULT_ORIGINATOR
        user_agent = oauth.resolve_user_agent(settings["user_agent"])
        if (
            self._can_share_catalog_http()
            and oauth.fetch_models is oauth._default_fetch_models
        ):
            async with self.source_transport(snapshot) as (transport, _):
                return await oauth.fetch_models(
                    snapshot.access_token,
                    snapshot.account_id,
                    settings["proxy"],
                    originator,
                    user_agent,
                    http_client=transport,
                )
        return await oauth.fetch_models(
            snapshot.access_token,
            snapshot.account_id,
            settings["proxy"],
            originator,
            user_agent,
        )

    async def get_models(self) -> list[str]:
        try:
            coordinator = runtime.get_coordinator()
            source_id = self._source_id
            settings = coordinator.source_settings(source_id)
            snapshot = await coordinator.get_snapshot(source_id)
            try:
                models = await self._fetch_models_for_snapshot(snapshot, settings)
            except CredentialExpiredError:
                snapshot = await coordinator.get_snapshot(
                    source_id,
                    force_refresh=True,
                    check_cooldown=False,
                )
                models = await self._fetch_models_for_snapshot(snapshot, settings)
            if models:
                return models
            logger.warning("OpenAI Codex model catalog contained no model IDs.")
        except (CredentialError, CredentialExpiredError):
            return list(CODEX_FALLBACK_MODELS)
        except Exception as exc:  # noqa: BLE001 - catalog failure uses offline fallback
            logger.error(
                "OpenAI Codex model catalog failed: %s", oauth.safe_error_summary(exc)
            )
        return list(CODEX_FALLBACK_MODELS)

    async def _subscription_cooldown_error(
        self,
        snapshot: CredentialSnapshot,
        error: Exception,
        *,
        rotating: bool = False,
    ) -> CredentialCooldownError:
        coordinator = runtime.get_coordinator()
        source = snapshot.source_id
        reset = usage_service.quota_reset(error)
        current = await coordinator.mark_cooling(
            source,
            reset or int(time.time()) + 300,
            expected_access_token=snapshot.access_token,
        )

        async def refine():
            try:
                if not _same_login(snapshot, coordinator.read_snapshot(source)):
                    return current
                usage = await coordinator.get_usage(
                    source,
                    lambda login: usage_service.fetch_usage(login, attempts=2),
                    force_refresh=True,
                )
                until = usage_service.cooldown_until_from_usage(usage)
                if until and _same_login(snapshot, coordinator.read_snapshot(source)):
                    return await coordinator.mark_cooling(
                        source,
                        until,
                        expected_access_token=snapshot.access_token,
                    )
            except Exception as exc:  # noqa: BLE001 - keep the provisional cooldown
                logger.warning(
                    "OpenAI Codex quota lookup failed: %s",
                    oauth.safe_error_summary(exc),
                )
            return current

        if not reset and _same_login(snapshot, current):
            if rotating:
                runtime.run_background(refine())
            else:
                current = await refine()
        return CredentialCooldownError(current.cooldown_until, current.cooldown_reason)

    async def _stream_with_current_credentials(
        self,
        payloads: dict[str, Any],
        tools: Any,
        *,
        request_max_retries: int | None,
        conversation_id: str | None = None,
        session_scope: bytes | None = None,
        session_effort: str | None = None,
        reply_language: str | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        coordinator = runtime.get_coordinator()
        candidates = coordinator.providers.candidates(self._source_id)
        automatic = coordinator.providers.routing_mode(self._source_id) == "auto"
        if not automatic:
            async with aclosing(
                self._stream_from_source(
                    self._source_id,
                    payloads,
                    tools,
                    request_max_retries=request_max_retries,
                    session_scope=session_scope,
                    session_effort=session_effort,
                    conversation_id=conversation_id,
                    reply_language=reply_language,
                )
            ) as stream:
                async for response in stream:
                    yield response
            return

        budget = RequestBudget(_attempt_limit(request_max_retries))
        failures: list[tuple[str, str]] = []
        seen: set[str] = set()
        emitted = False
        try:
            async with asyncio.timeout(ROUTING_TIMEOUT_SECONDS) as deadline:
                # The deadline bounds finding a source that accepts the request.
                # Once a stream is open, the model may think for longer than the
                # deadline before its first delta. A source that fails after that
                # gives the next one a fresh window rather than an expired one.
                loop = asyncio.get_running_loop()
                startup_deadline = deadline.when()

                def stream_opened() -> None:
                    nonlocal startup_deadline
                    startup_deadline = None
                    deadline.reschedule(None)

                for source_id in candidates:
                    if startup_deadline is None:
                        startup_deadline = loop.time() + ROUTING_TIMEOUT_SECONDS
                    deadline.reschedule(startup_deadline)
                    try:
                        coordinator.ensure_inference_available(source_id)
                        initial = coordinator.read_snapshot(source_id)
                        identity = initial.account_id or initial.access_token
                        if identity and identity in seen:
                            failures.append((source_id, "duplicate_account"))
                            continue
                        if budget.remaining <= 0:
                            raise RoutingBudgetError()
                        async with aclosing(
                            self._stream_from_source(
                                source_id,
                                payloads,
                                tools,
                                request_max_retries=min(
                                    SOURCE_ATTEMPTS, budget.remaining
                                ),
                                session_effort=session_effort,
                                session_scope=session_scope,
                                budget=budget,
                                seen=seen,
                                on_stream_open=stream_opened,
                                conversation_id=conversation_id,
                                reply_language=reply_language,
                            )
                        ) as stream:
                            async for response in stream:
                                emitted = True
                                # Disable the startup deadline before yielding to the consumer.
                                deadline.reschedule(None)
                                yield response
                        return
                    except RoutingBudgetError:
                        failures.append((source_id, "attempt_limit"))
                        raise RoutingExhaustedError(failures, "attempt_limit") from None
                    except Exception as exc:
                        if emitted:
                            raise
                        reasons = (
                            (ProviderDisabledError, "disabled"),
                            (CredentialRefreshError, "temporary"),
                            (CredentialCooldownError, "cooling"),
                            (ReauthenticationRequiredError, "reauth_required"),
                            (CredentialsNotConfiguredError, "not_logged_in"),
                            (CredentialSchemaError, "invalid_credentials"),
                        )
                        reason = next(
                            (value for cls, value in reasons if isinstance(exc, cls)),
                            None,
                        )
                        if reason is None:
                            if isinstance(exc, CredentialError):
                                raise
                            kind = oauth.classify_codex_error(exc)
                            if kind not in {"temporary", "rate_limit"}:
                                raise
                            reason = kind
                        failures.append((source_id, reason))
                raise RoutingExhaustedError(failures) from None
        except TimeoutError:
            if budget.cancelled_during_send:
                raise StreamInterrupted("Codex request delivery uncertain.") from None
            if emitted:
                raise
            raise RoutingExhaustedError(failures, "startup_timeout") from None

    def _effective_model(self, payloads: dict[str, Any]) -> str:
        custom_extra_body = getattr(self, "provider_config", {}).get(
            "custom_extra_body"
        )
        return str(
            (
                custom_extra_body.get("model")
                if isinstance(custom_extra_body, dict)
                else None
            )
            or payloads.get("model")
            or (self.get_model() if hasattr(self, "model_name") else "")
            or "unknown"
        )

    async def initialize(self) -> None:
        # AstrBot creates providers after plugin initialization, before inst_map
        # contains this instance. A concurrent first turn shares the same fetch.
        self.preload_tiers()

    def preload_tiers(self, only: str | None = None) -> bool:
        try:
            coordinator = runtime.get_coordinator()
            registry = coordinator.providers
            sources = registry.candidates(self._source_id)
        except CredentialError:
            return False

        async def preload(source):
            if (
                getattr(self, "_terminated", False)
                or runtime.get_coordinator() is not coordinator
            ):
                return
            try:
                snapshot = coordinator.ensure_inference_available(source)
            except CredentialError:
                return
            if snapshot.access_token and not snapshot.is_access_token_expired():
                await self._resolve_service_tier(
                    coordinator, snapshot, self.get_model()
                )

        for source in sources:
            if only and source != only:
                continue
            if registry.service_tier(source) != "standard":
                # Explicit login changes must re-read the active account.
                try:
                    proxy = coordinator.source_settings(source)["proxy"]
                except CredentialError:
                    continue
                key = (id(coordinator), source, proxy) if only is None else None
                runtime.run_background(preload(source), preload=key)
        return only in sources

    async def _resolve_service_tier(
        self,
        coordinator: Any,
        snapshot: CredentialSnapshot,
        model: str,
    ) -> str | None:
        preferred_tier = coordinator.providers.service_tier(snapshot.source_id)
        if preferred_tier == "standard":
            return None
        settings = coordinator.source_settings(snapshot.source_id)
        supported = await oauth.ensure_service_tier_catalog(
            model,
            snapshot.access_token,
            snapshot.account_id,
            settings["proxy"] or None,
            settings["originator"] or DEFAULT_ORIGINATOR,
            oauth.resolve_user_agent(settings["user_agent"]),
            source_id=snapshot.source_id,
            transport_factory=(
                (lambda: self.source_transport(snapshot))
                if self._can_share_catalog_http()
                else None
            ),
        )
        if supported is None or preferred_tier in supported:
            return preferred_tier
        return "priority" if "priority" in supported else None

    async def _stream_from_source(
        self,
        source_id: str,
        payloads: dict[str, Any],
        tools: Any,
        *,
        request_max_retries: int | None,
        conversation_id: str | None = None,
        session_scope: bytes | None = None,
        session_effort: str | None = None,
        reply_language: str | None = None,
        budget: RequestBudget | None = None,
        seen: set[str] | None = None,
        on_stream_open: Callable[[], None] | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        coordinator = runtime.get_coordinator()
        retry_after_credential_error = True
        refresh_reacquires = 0
        emitted_chunk = False
        base_payloads = _clone_request_payload(payloads)
        selected_identity: str | None = None

        def validate():
            current = coordinator.ensure_inference_available(source_id)
            if not _same_login(current, snapshot):
                raise CredentialSourceError(
                    "The Provider login changed before dispatch. Retry the request."
                )
            proxy = coordinator.source_settings(source_id)["proxy"]
            if (
                getattr(self, "_terminated", False)
                or runtime.get_coordinator() is not coordinator
                or binding is None
                or self._transport_pool.binding(
                    source_id, self._http_owner, self._http_fingerprint(snapshot, proxy)
                )
                is not binding
            ):
                raise CredentialSourceError(
                    "The Provider transport was retired before dispatch."
                )

        def guard():
            nonlocal dispatched
            validate()
            dispatched = True
            if budget is not None:
                budget.consume()

        while True:
            dispatched = False
            binding: object | None = None
            coordinator.ensure_inference_available(source_id)
            snapshot = await coordinator.get_snapshot(source_id)
            coordinator.ensure_inference_available(source_id)
            initial_proxy = coordinator.source_settings(source_id)["proxy"]
            effective_model = self._effective_model(base_payloads)
            service_tier = await self._resolve_service_tier(
                coordinator, snapshot, effective_model
            )
            identity = snapshot.account_id or snapshot.access_token
            if seen is not None and identity != selected_identity:
                if identity in seen:
                    raise CredentialSourceError(
                        "The selected account changed to an already attempted account."
                    )
                seen.add(identity)
                selected_identity = identity

            def record_limits(
                windows: list[dict[str, Any]],
                *,
                current: CredentialSnapshot = snapshot,
            ) -> None:
                coordinator.record_passive_usage(
                    current.source_id,
                    windows,
                    expected_access_token=current.access_token,
                    expected_account_id=current.account_id,
                    expected_origin=current.credential_origin,
                )

            try:
                async with (
                    self._source_client(snapshot) as request_client,
                    aclosing(
                        self._query_stream(
                            request_client,
                            _clone_request_payload(base_payloads),
                            tools,
                            request_max_retries=request_max_retries,
                            session_effort=session_effort,
                            service_tier=service_tier,
                            conversation_id=conversation_id,
                            before_attempt=guard,
                            budget=budget,
                            validate=validate,
                            snapshot=snapshot,
                            session_scope=session_scope,
                            on_stream_open=on_stream_open,
                            reply_language=reply_language,
                            on_rate_limits=record_limits,
                        )
                    ) as stream,
                ):
                    # The same lease spans retries. An in-flight response can
                    # finish, but every new send must still own this binding.
                    binding = self._transport_pool.binding(source_id, self._http_owner)
                    async for response in stream:
                        emitted_chunk = True
                        if not response.is_chunk and response.role != "err":
                            response._codex_image_account = (
                                image_generation.ChatAccount(
                                    self.provider_config.get("id", ""),
                                    source_id,
                                    image_generation.account_identity(snapshot),
                                )
                            )
                        yield response
                return
            except Exception as exc:
                if (
                    isinstance(exc, CredentialSourceError)
                    and not dispatched
                    and not emitted_chunk
                    and refresh_reacquires < 2
                    and not getattr(self, "_terminated", False)
                    and runtime.get_coordinator() is coordinator
                    and not self._transport_pool.closed
                ):
                    try:
                        current = coordinator.ensure_inference_available(source_id)
                        current_proxy = coordinator.source_settings(source_id)["proxy"]
                    except CredentialError:
                        current = None
                        current_proxy = None
                    if (
                        current is not None
                        and current_proxy == initial_proxy
                        and current.credential_origin == snapshot.credential_origin
                        and bool(current.account_id)
                        and current.account_id == snapshot.account_id
                        and not _same_login(current, snapshot)
                    ):
                        refresh_reacquires += 1
                        continue
                error_kind = oauth.classify_codex_error(exc)
                if error_kind == "usage_limit":
                    cooldown_error = await self._subscription_cooldown_error(
                        snapshot,
                        exc,
                        rotating=budget is not None and budget.remaining > 0,
                    )
                    raise cooldown_error from exc
                if not emitted_chunk and oauth.is_service_tier_rejection(
                    exc, service_tier
                ):
                    oauth.invalidate_tiers(snapshot.access_token, snapshot.account_id)
                    try:
                        account_name = str(
                            coordinator.source(source_id).get("name") or source_id
                        )
                    except CredentialError:
                        account_name = source_id
                    raise ServiceTierUnsupportedError(
                        account_name=account_name,
                        model=effective_model,
                        service_tier=service_tier,
                    ) from None
                if (
                    error_kind == "credential"
                    and retry_after_credential_error
                    and not emitted_chunk
                ):
                    retry_after_credential_error = False
                    coordinator.providers.ensure_enabled(source_id)
                    if budget is not None and budget.remaining <= 0:
                        raise RoutingBudgetError() from None
                    await coordinator.get_snapshot(
                        source_id,
                        force_refresh=True,
                        check_cooldown=False,
                    )
                    continue
                if error_kind == "credential" and not emitted_chunk:
                    coordinator.mark_reauthentication(snapshot)
                    raise ReauthenticationRequiredError(
                        "Sign in to this Provider again.",
                        credential_origin=snapshot.credential_origin,
                    ) from None
                raise

    async def text_chat(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        tool_choice="auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        final_response = None
        async for chunk in self.text_chat_stream(
            prompt=prompt,
            session_id=session_id,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=system_prompt,
            tool_calls_result=tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            tool_choice=tool_choice,
            request_max_retries=request_max_retries,
            **kwargs,
        ):
            if not chunk.is_chunk:
                final_response = chunk
        if final_response is None:
            reply_language = (
                await messages.resolve_language(runtime.get_context(), session_id)
                if messages.is_auto()
                else None
            )
            raise RuntimeError(
                messages.text("provider.no_response", lang=reply_language)
            )
        return final_response

    async def text_chat_stream(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        tool_choice="auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMResponse, None]:
        conversation_id = kwargs.pop("conversation_id", None)
        payloads, _ = await self._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            astrbot_image_bridge.shape_messages(
                self._ensure_message_to_dicts(contexts), codex=True
            ),
            system_prompt,
            tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            **kwargs,
        )
        media_input.prepare_media(
            payloads["input"],
            self._effective_model(payloads),
            self.provider_config,
            video_input.current_video.get(),
        )
        search = scoped_search.current_search.get()
        if search and search.links_only_delivery and payloads["input"]:
            invocation, confirmation = search.links_only_delivery
            last = payloads["input"][-1]
            if (
                last.get("type") == "function_call_output"
                and last["call_id"] == invocation.call_id
            ):
                chain = MessageChain().message(confirmation)
                yield LLMResponse("assistant", result_chain=chain, is_chunk=True)
                final = LLMResponse("assistant", result_chain=chain)
                final._codex_image_account = invocation.account
                yield final
                return
        session_scope = _session_scope(session_id, conversation_id)
        await image_input.resize_input_images(
            payloads["input"], cache=self._image_cache, scope=session_scope
        )
        if (func_tool and not func_tool.empty()) or (
            runtime.native_web_search_enabled() and tool_choice != "auto"
        ):
            payloads["tool_choice"] = tool_choice
        custom_extra_body = self.provider_config.get("custom_extra_body")
        if not (
            isinstance(custom_extra_body, dict)
            and custom_extra_body.get("prompt_cache_key")
        ):
            cache_key = codex_request.prompt_cache_key(session_id, payloads)
            if cache_key:
                payloads.setdefault("prompt_cache_key", cache_key)
        session_effort = await effort.get_session_effort(session_id)
        reply_language = (
            await messages.resolve_language(runtime.get_context(), session_id)
            if messages.is_auto()
            else None
        )
        emitted = False
        try:
            async with aclosing(
                self._stream_with_current_credentials(
                    payloads,
                    func_tool,
                    conversation_id=conversation_id,
                    request_max_retries=request_max_retries,
                    session_scope=session_scope,
                    session_effort=session_effort,
                    reply_language=reply_language,
                )
            ) as stream:
                async for item in stream:
                    emitted = True
                    yield item
        except EmptyImageFollowupError:
            # AstrBot can retry the text continuation even after reasoning deltas.
            raise
        except Exception as exc:
            if not emitted and not isinstance(exc, StreamInterrupted):
                localized = _localize_provider_error(exc, lang=reply_language)
                if localized is not None:
                    exc.args = (localized,)
                raise
            # AstrBot can retry on exceptions or on an error before any chunk.
            # A tool may have started before the first text or reasoning delta.
            message = messages.text("stream.interrupted", lang=reply_language)
            if not emitted:
                yield LLMResponse(role="err", completion_text=message, is_chunk=True)
            failure = LLMResponse(role="err", completion_text=message)
            failure._codex_delivery_unknown = True
            yield failure
