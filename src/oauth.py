"""Codex OAuth token handling for the ChatGPT subscription backend.

Protocol constants and helpers follow the implementations in opencode,
openclaw, hermes-agent and magpie. The access token is a JWT obtained from a
Codex OAuth flow; API calls go to the Responses-style endpoint under
`chatgpt.com/backend-api/codex`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import platform
import re
import ssl
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger
from astrbot.core.utils.network_utils import is_connection_error
from httpx import HTTPStatusError
from openai import APIConnectionError, APIError

from .credential_store import (
    DIRECT_PROXY,
    CredentialError,
    CredentialRefreshError,
    ReauthenticationRequiredError,
    token_account_id,
)

CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_BASE = "https://chatgpt.com/backend-api/codex"
CODEX_MODELS_URL = f"{CODEX_BASE}/models"
# Window durations come from the response; Pro may return only a weekly window.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

# Codex CLI's device login (device_code_auth.rs): request a user code, let the
# user enter it at codex/device, poll for the authorization code, then exchange
# it for tokens. The server returns the PKCE code_verifier with that code.
CODEX_DEVICE_ACCOUNTS_BASE = "https://auth.openai.com/api/accounts"
CODEX_DEVICE_USERCODE_URL = f"{CODEX_DEVICE_ACCOUNTS_BASE}/deviceauth/usercode"
CODEX_DEVICE_TOKEN_URL = f"{CODEX_DEVICE_ACCOUNTS_BASE}/deviceauth/token"
CODEX_DEVICE_VERIFY_URL = "https://auth.openai.com/codex/device"
CODEX_OAUTH_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"
CODEX_DEVICE_LOGIN_TIMEOUT = 15 * 60

# Models reachable through a ChatGPT subscription. The live catalog comes from
# GET /codex/models; this list is the offline fallback for the WebUI dropdown.
CODEX_FALLBACK_MODELS = [
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.5-pro",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex",
    "gpt-5.3-codex-spark",
]

# Cloudflare whitelists first-party clients by the originator header; the real
# Rust Codex CLI sends `codex_cli_rs`. Both are overridable per-provider.
DEFAULT_ORIGINATOR = "codex_cli_rs"

# The backend gates its newest models on the Codex version a client names, in
# both its User-Agent and the model catalog query: an older or placeholder
# version can get 404 "Model not found" for a model the catalog lists.
CODEX_CLIENT_VERSION = "0.180.0"
_CODEX_NPM_LATEST = "https://registry.npmjs.org/@openai/codex/latest"
_USER_AGENT_MARKER = "astrbot-plugin-openai-oauth"
_VERSION_PATTERN = re.compile(r"\d+(?:\.\d+)+")
_VERSION_CACHE_SECONDS = 600
_codex_home: Path | None = None
_version_cache: tuple[float, Path | None, str] | None = None
_published_version = CODEX_CLIENT_VERSION


@lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    try:
        from astrbot.utils.http_ssl_common import build_ssl_context_with_certifi
    except ImportError:
        return ssl.create_default_context()
    return build_ssl_context_with_certifi()


def http_proxy_options(proxy: str | None) -> dict[str, Any]:
    if proxy == DIRECT_PROXY:
        return {"trust_env": False}
    return {"proxy": proxy} if proxy else {}


def create_proxy_client(
    provider_label: str,
    proxy: str | None = None,
    *,
    headers: dict[str, str] | None = None,
    verify: Any = None,
    httpx_module: Any = httpx,
) -> httpx.AsyncClient:
    """Create an httpx AsyncClient without logging proxy URLs or credentials."""
    del provider_label
    resolved_verify = _tls_context() if verify is None else verify
    kwargs: dict[str, Any] = {
        "verify": resolved_verify,
        "http2": False,
        "headers": headers,
    }
    kwargs.update(http_proxy_options(proxy))
    return httpx_module.AsyncClient(**kwargs)


_default_proxy_client = create_proxy_client


def _platform_label() -> str:
    """Describe the host like Codex CLI does, e.g. ``Linux 6.8.0; x86_64``."""
    system = platform.system() or "Unknown"
    if system == "Darwin":
        system, release = "Mac OS", platform.mac_ver()[0]
    else:
        release = platform.release()
    match = _VERSION_PATTERN.search(release or "")
    label = f"{system} {match.group(0)}" if match else system
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine() or "unknown"
    )
    return f"{label}; {machine}"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def set_codex_home(path: str | os.PathLike[str] | None) -> None:
    """Remember where local Codex keeps its files for version discovery."""
    global _codex_home, _version_cache
    _codex_home = Path(path) if path else None
    _version_cache = None


async def refresh_published_version(proxy: str | None = None) -> None:
    """Read the stable npm release using a separate, unauthenticated client."""
    global _published_version
    try:
        async with create_proxy_client("Codex npm registry", proxy) as client:
            response = await client.get(_CODEX_NPM_LATEST, timeout=8)
            response.raise_for_status()
            data = response.json()
        version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(version, str) or not re.fullmatch(
            r"(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,5})",
            version,
        ):
            raise ValueError("Invalid stable Codex version")
        _published_version = version
    except Exception as exc:  # noqa: BLE001 - discovery is optional
        logger.debug("Codex npm version check failed: %s", type(exc).__name__)


def _local_client_version() -> str:
    """Cache the greater of the built-in version and local catalog version."""
    global _version_cache
    now = time.monotonic()
    if (
        _version_cache is not None
        and _version_cache[1] == _codex_home
        and now - _version_cache[0] < _VERSION_CACHE_SECONDS
    ):
        return _version_cache[2]
    version = CODEX_CLIENT_VERSION
    home = (
        _codex_home
        or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    )
    try:
        cached = json.loads((home / "models_cache.json").read_text("utf-8"))
        match = _VERSION_PATTERN.fullmatch(str(cached.get("client_version", "")))
        if match and _version_key(match.group(0)) > _version_key(version):
            version = match.group(0)
    except (OSError, ValueError, AttributeError):
        pass
    _version_cache = (now, _codex_home, version)
    return version


def codex_client_version() -> str:
    return max(_local_client_version(), _published_version, key=_version_key)


def default_user_agent() -> str:
    """Return a Codex CLI style User-Agent naming the current client version."""
    return (
        f"codex_cli_rs/{codex_client_version()} ({_platform_label()}) "
        f"{_USER_AGENT_MARKER}"
    )


def resolve_user_agent(configured: Any) -> str:
    """Use a custom User-Agent as is; plugin defaults track the Codex version."""
    value = configured.strip() if isinstance(configured, str) else ""
    if not value or (value.startswith("codex_cli_rs/") and _USER_AGENT_MARKER in value):
        return default_user_agent()
    return value


def client_version_header(user_agent: str) -> str:
    """Name the same Codex version in the ``version`` header as the User-Agent."""
    match = re.match(r"codex_cli_rs/(\d+(?:\.\d+)+)", user_agent)
    return match.group(1) if match else codex_client_version()


async def refresh_access_token(creds: dict, proxy: str | None = None) -> dict:
    """Refresh the access token via the OAuth refresh-token grant.

    Refresh tokens are single-use and may rotate, so the response's
    refresh_token (when present) replaces the stored one. Returns an updated
    credential dict (access_token, refresh_token, expires).
    """
    refresh_token = creds.get("refresh_token")
    if not refresh_token:
        raise ValueError("No refresh_token available to refresh with")
    client = create_proxy_client("OpenAI Codex", proxy)
    try:
        resp = await client.post(
            CODEX_OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CODEX_OAUTH_CLIENT_ID,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 - sanitize token endpoint failures
        logger.error(
            "OpenAI Codex token refresh request failed: %s", safe_error_summary(exc)
        )
        if classify_codex_error(exc) == "credential":
            raise ReauthenticationRequiredError(
                "OpenAI credentials require reauthorization."
            ) from None
        raise CredentialRefreshError(
            "OpenAI credential refresh failed. Retry the request."
        ) from None
    finally:
        await client.aclose()

    updated = dict(creds)
    updated["access_token"] = data["access_token"]
    if data.get("refresh_token"):
        updated["refresh_token"] = data["refresh_token"]
    if data.get("id_token"):
        updated["id_token"] = data["id_token"]
    updated["expires"] = int(time.time()) + int(data.get("expires_in", 3600))
    return updated


_MODEL_ID_KEYS = ("slug", "id", "model", "name")


def _catalog_items(data: Any) -> list[dict]:
    """Return the visible model entries of a /codex/models payload in order."""
    items: list[Any] = []
    if isinstance(data, dict):
        for key in ("models", "data", "items"):
            value = data.get(key)
            if isinstance(value, list):
                items.extend(value)
    elif isinstance(data, list):
        items = list(data)
    entries = [
        item
        for item in items
        if isinstance(item, dict) and item.get("visibility") != "hide"
    ]

    def priority(item: dict) -> int | float:
        value = item.get("priority")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return math.inf
        return value

    # Codex orders its picker by priority; entries without one keep their place.
    return sorted(entries, key=priority)


def _catalog_model_id(item: dict) -> str:
    for key in _MODEL_ID_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# Model capabilities from the live catalog.
_CATALOG_FAILURE_COOLDOWN_SECONDS = 60.0
_catalog_efforts: dict[str, tuple[str, ...]] = {}
_catalog_audio: dict[str, bool] = {}
_TIER_TTL = 900
_Tiers = dict[str, tuple[str, ...]]
_Route = tuple[str, str, str]
_catalog_cache_dir: Path | None = None
_catalog_service_tiers: dict[str, tuple[float, _Tiers]] = {}
_catalog_fetch_failed_until: dict[_Route, float] = {}
_catalog_fetch_tasks: dict[_Route, asyncio.Task[None]] = {}
_LocalCatalog = tuple[Path, int, dict[str, tuple[str, ...]], dict[str, bool]]
_local_catalog: _LocalCatalog | None = None


def _effort_name(value: str) -> str:
    # Codex CLI calls the top level "ultra" and sends it as "max".
    value = value.strip().lower()
    return "max" if value == "ultra" else value


def _catalog_account_key(access_token: str, account_id: str = "") -> str:
    resolved = account_id or token_account_id(access_token)
    if resolved:
        return resolved
    return hashlib.sha256(access_token.encode()).hexdigest() if access_token else ""


def _catalog_efforts_by_model(data: Any) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    for item in _catalog_items(data):
        model_id = _catalog_model_id(item)
        levels = item.get("supported_reasoning_levels")
        if not model_id or not isinstance(levels, list):
            continue
        efforts = tuple(
            dict.fromkeys(
                _effort_name(level["effort"])
                for level in levels
                if isinstance(level, dict)
                and isinstance(level.get("effort"), str)
                and level["effort"].strip()
            )
        )
        if efforts:
            result[model_id] = efforts
    return result


def _catalog_service_tiers_by_model(data: Any) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    for item in _catalog_items(data):
        model_id = _catalog_model_id(item)
        tiers_raw = item.get("service_tiers")
        if not model_id or not isinstance(tiers_raw, list):
            continue
        parsed: list[str] = []
        valid = True
        for entry in tiers_raw:
            tier_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(tier_id, str) or not tier_id.strip():
                valid = False
                break
            parsed.append(tier_id.strip().lower())
        if valid:
            result[model_id] = tuple(dict.fromkeys(parsed))
    return result


def _audio_by_model(data: Any) -> dict[str, bool]:
    return {
        model: "audio" in modalities
        for item in _catalog_items(data)
        if (model := _catalog_model_id(item))
        and isinstance(modalities := item.get("input_modalities"), list)
    }


def remember_catalog(data: Any) -> None:
    """Keep model capabilities from the live catalog."""
    _catalog_efforts.update(_catalog_efforts_by_model(data))
    _catalog_audio.update(_audio_by_model(data))


def _read_local_catalog() -> _LocalCatalog | None:
    global _local_catalog
    home = (
        _codex_home
        or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    )
    path = home / "models_cache.json"
    try:
        mtime = path.stat().st_mtime_ns
        if _local_catalog is None or _local_catalog[:2] != (path, mtime):
            data = json.loads(path.read_text("utf-8"))
            _local_catalog = (
                path,
                mtime,
                _catalog_efforts_by_model(data),
                _audio_by_model(data),
            )
    except (OSError, ValueError):
        return None
    return _local_catalog


def supported_efforts(model: Any) -> tuple[str, ...] | None:
    """Use the live reasoning catalog or the local Codex cache before discovery."""
    if not isinstance(model, str) or not model:
        return None
    if model in _catalog_efforts:
        return _catalog_efforts[model]
    local = _read_local_catalog()
    return local[2].get(model) if local else None


def supports_audio(model: str, config: dict) -> bool:
    """Respect explicit AstrBot exclusions and known upstream capabilities."""
    modalities = config.get("modalities")
    if modalities and "audio" not in modalities:
        return False
    if model in _catalog_audio:
        return _catalog_audio[model]
    local = _read_local_catalog()
    if local and model in local[3]:
        return local[3][model]
    return model == "gpt-6.3-astra"


def _tier_path(key: str) -> Path | None:
    if not key or _catalog_cache_dir is None:
        return None
    return _catalog_cache_dir / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _cached_tiers(key: str) -> _Tiers | None:
    now = time.time()
    if key in _catalog_service_tiers:
        expires, tiers = _catalog_service_tiers[key]
        if now < expires:
            return tiers
        del _catalog_service_tiers[key]
    if (path := _tier_path(key)) is None:
        return None
    try:
        with path.open("rb") as f:
            expires = os.fstat(f.fileno()).st_mtime + _TIER_TTL
            if not now < expires <= now + _TIER_TTL:
                return None
            raw = json.load(f)
        if not isinstance(raw, dict) or not all(
            isinstance(ids, list) and all(isinstance(t, str) for t in ids)
            for ids in raw.values()
        ):
            return None
        tiers = {model: tuple(ids) for model, ids in raw.items()}
        _catalog_service_tiers[key] = expires, tiers
        return tiers
    except (OSError, ValueError):
        return None


def _save_tiers(key: str, tiers: _Tiers) -> None:
    _catalog_service_tiers[key] = time.time() + _TIER_TTL, tiers
    if (path := _tier_path(key)) is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            try:
                f.write(json.dumps(tiers).encode())
                f.close()
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not persist Codex service tiers")


def invalidate_tiers(access_token: str, account_id: str) -> None:
    key = _catalog_account_key(access_token, account_id)
    _catalog_service_tiers.pop(key, None)
    if (path := _tier_path(key)) is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove stale Codex service tiers")


async def ensure_service_tier_catalog(
    model: str,
    access_token: str,
    account_id: str = "",
    proxy: str | None = None,
    originator: str = DEFAULT_ORIGINATOR,
    user_agent: str = "",
    *,
    source_id: str = "",
    transport_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
) -> tuple[str, ...] | None:
    """Return cached or freshly fetched ``service_tier`` capabilities for ``account_id``."""
    key = _catalog_account_key(access_token, account_id)
    if (tiers := _cached_tiers(key)) is not None:
        return tiers.get(model)
    route = (key, source_id, hashlib.sha256((proxy or "").encode()).hexdigest())
    if not key or time.monotonic() < _catalog_fetch_failed_until.get(route, 0.0):
        return None
    task = _catalog_fetch_tasks.get(route)
    if task is None:

        async def fetch() -> None:
            try:
                if transport_factory is not None:
                    async with transport_factory() as leased:
                        client = leased[0] if isinstance(leased, tuple) else leased
                        await _fetch_model_catalog(
                            access_token,
                            account_id,
                            proxy,
                            originator,
                            user_agent,
                            http_client=client,
                        )
                else:
                    await _fetch_model_catalog(
                        access_token,
                        account_id,
                        proxy,
                        originator,
                        user_agent,
                    )
            except CredentialError as exc:
                logger.debug(
                    "OpenAI Codex capability catalog lease skipped: %s",
                    type(exc).__name__,
                )
            except Exception as exc:  # noqa: BLE001 - capability probe never refreshes or blocks dispatch
                _catalog_fetch_failed_until[route] = (
                    time.monotonic() + _CATALOG_FAILURE_COOLDOWN_SECONDS
                )
                logger.warning(
                    "OpenAI Codex capability catalog fetch failed: %s",
                    safe_error_summary(exc),
                )
            else:
                if key in _catalog_service_tiers:
                    _catalog_fetch_failed_until.pop(route, None)
                else:
                    # A models-only response is useful for listing, not tier resolution.
                    _catalog_fetch_failed_until[route] = (
                        time.monotonic() + _CATALOG_FAILURE_COOLDOWN_SECONDS
                    )
            finally:
                _catalog_fetch_tasks.pop(route, None)

        task = asyncio.create_task(fetch())
        _catalog_fetch_tasks[route] = task
    await asyncio.shield(task)
    return (_cached_tiers(key) or {}).get(model)


def extract_model_ids(data: Any) -> list[str]:
    """Defensively extract one identifier per visible model from /codex/models."""
    ids: list[str] = []
    for item in _catalog_items(data):
        model_id = _catalog_model_id(item)
        if model_id and model_id not in ids:
            ids.append(model_id)
    return ids


async def fetch_models(
    access_token: str,
    account_id: str = "",
    proxy: str | None = None,
    originator: str = DEFAULT_ORIGINATOR,
    user_agent: str = "",
    *,
    http_client: Any = None,
) -> list[str]:
    """Fetch and normalize the live Codex model catalog."""
    data = await _fetch_model_catalog(
        access_token,
        account_id,
        proxy,
        originator,
        user_agent,
        http_client=http_client,
    )
    remember_catalog(data)
    return extract_model_ids(data)


_default_fetch_models = fetch_models


async def _fetch_model_catalog(
    access_token: str,
    account_id: str,
    proxy: str | None,
    originator: str,
    user_agent: str,
    *,
    http_client: Any = None,
) -> Any:
    """Fetch the live catalog and cache speed tiers for the requesting account."""
    user_agent = resolve_user_agent(user_agent)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "originator": originator,
        "User-Agent": user_agent,
        "version": client_version_header(user_agent),
        "Accept": "application/json",
    }
    if account_id:
        headers["chatgpt-account-id"] = account_id
    client = (
        http_client
        if http_client is not None
        else create_proxy_client("OpenAI Codex", proxy)
    )
    try:
        resp = await client.get(
            CODEX_MODELS_URL,
            params={"client_version": client_version_header(user_agent)},
            headers=headers,
            timeout=10,
        )
        try:
            resp.raise_for_status()
        except HTTPStatusError as exc:
            if classify_codex_error(exc) == "credential":
                raise CredentialExpiredError() from exc
            raise
        data = resp.json()
        key = _catalog_account_key(access_token, account_id)
        tiers = _catalog_service_tiers_by_model(data)
        if tiers:
            _save_tiers(key, tiers)
        return data
    finally:
        if http_client is None:
            await client.aclose()


class DeviceAuthError(Exception):
    """A device login failed for good (not enabled, denied, and so on).

    The message is shown in chat; ``code`` is what the Plugin View translates.
    """

    code = "login_failed"

    def __init__(self, *args: object, code: str | None = None) -> None:
        super().__init__(*args)
        if code is not None:
            self.code = code


class DeviceAuthTimeout(DeviceAuthError):
    """The device code expired before the user authorized it."""

    code = "device_code_expired"


class CredentialExpiredError(Exception):
    """The upstream rejected the access token; credential recovery is required."""


class StreamEventError(RuntimeError):
    """An upstream Responses stream reported a failure event."""

    def __init__(
        self,
        message: str,
        *,
        code: Any = None,
        param: Any = None,
        body: Any = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.param = param
        self.body = body
        self.status_code = status_code


def _status_code(error: BaseException) -> int | None:
    for attr in ("status_code", "status", "code"):
        value = getattr(error, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(error, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def _error_param_and_details(error: BaseException) -> tuple[str, str, str, str]:
    param = getattr(error, "param", "")
    code = getattr(error, "code", "")
    error_type = getattr(error, "type", "")
    message = ""
    body = getattr(error, "body", None)
    if body is None and isinstance(error, HTTPStatusError):
        try:
            body = error.response.json()
        except ValueError:
            pass
    if isinstance(body, dict):
        nested = body.get("error")
        if not isinstance(nested, dict) and "detail" in body:
            detail = body.get("detail")
            if isinstance(detail, dict):
                nested = detail
            elif isinstance(detail, str) and not message:
                message = detail
        payload = nested if isinstance(nested, dict) else body
        param = payload.get("param", param)
        code = payload.get("code", nested if isinstance(nested, str) else code)
        error_type = payload.get("type", error_type)
        message = payload.get("message", message)
    elif isinstance(body, str):
        if body.lower() in {"invalid_grant", "invalid_token"}:
            code = body
        elif not message:
            message = body
    if not message:
        message = str(error)
    return (
        str(param or "").lower(),
        str(code or "").lower(),
        str(error_type or "").lower(),
        str(message or "").lower(),
    )


def _error_details(error: BaseException) -> tuple[str, str, str]:
    _, code, error_type, message = _error_param_and_details(error)
    return code, error_type, message


_TIER_REJECTION_CUES = (
    "unsupported",
    "not supported",
    "invalid",
    "unavailable",
    "not available",
    "not enabled",
    "not allowed",
    "not permitted",
    "entitlement",
    "plan",
    "tier",
    "rejected",
    "forbidden",
    "denied",
    "upgrade",
    "requires",
)


def is_service_tier_rejection(error: BaseException, service_tier: str | None) -> bool:
    """Return whether an upstream error explicitly rejected the configured speed tier."""
    if service_tier not in {"priority", "ultrafast"}:
        return False
    if classify_codex_error(error) in {
        "credential",
        "usage_limit",
        "rate_limit",
        "temporary",
    }:
        return False
    status_code = _status_code(error)
    if status_code is not None and status_code not in {400, 403, 422}:
        return False
    param, code, error_type, message = _error_param_and_details(error)
    if param == "service_tier":
        return True
    if (
        "service_tier" in code
        or "service_tier" in error_type
        or "service_tier" in message
        or "service tier" in message
    ):
        return True
    combined = f"{code} {error_type} {message}"
    return (service_tier in code or service_tier in message) and any(
        cue in combined for cue in _TIER_REJECTION_CUES
    )


def classify_codex_error(error: BaseException) -> str:
    """Classify an upstream failure without exposing its raw payload."""
    if isinstance(error, APIConnectionError) or is_connection_error(error):
        return "temporary"
    status_code = _status_code(error)
    code, error_type, message = _error_details(error)
    if status_code == 401 or code in {"invalid_grant", "invalid_token"}:
        return "credential"
    if "usage_limit_reached" in (code, error_type) or (
        status_code == 429
        and ("usage_limit_reached" in code or "usage_limit_reached" in message)
    ):
        return "usage_limit"
    if status_code == 429 or code == "rate_limit_exceeded":
        return "rate_limit"
    if status_code in {408, 409, 500, 502, 503, 504, 529}:
        return "temporary"
    # SDK errors and decoded Responses events can carry just a service code.
    # Never infer retryability from a generic exception or a "try again" hint.
    if status_code is None and isinstance(error, (APIError, StreamEventError)):
        if code in {
            "server_error",
            "internal_server_error",
            "service_unavailable",
            "overloaded",
            "overloaded_error",
        }:
            return "temporary"
        if (
            isinstance(error, APIError)
            and not code
            and "servers are currently overloaded" in message
        ):
            return "temporary"
    return "other"


_SAFE_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "invalid_token",
        "rate_limit_exceeded",
        "usage_limit_reached",
        "server_error",
        "internal_server_error",
        "service_unavailable",
        "overloaded",
        "overloaded_error",
    }
)


def safe_error_summary(error: BaseException) -> str:
    """Log only a numeric HTTP status and allowlisted upstream error codes."""
    status = _status_code(error)
    code, _, _ = _error_details(error)
    safe_code = code if code in _SAFE_ERROR_CODES else "unknown"
    safe_status = status if status is not None and 100 <= status <= 599 else "unknown"
    return f"{type(error).__name__} status={safe_status} code={safe_code}"


def _poll_retry_delay(response: Any, fallback: float) -> float:
    """Honor delta-seconds or HTTP-date Retry-After without accepting nonfinite values."""
    value = getattr(response, "headers", {}).get("Retry-After", "")
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return fallback
    return max(fallback, delay) if math.isfinite(delay) else fallback


async def request_device_user_code(proxy: str | None = None) -> tuple[str, str, int]:
    """Request a device code; returns ``(device_auth_id, user_code, interval)``.

    The ChatGPT account must enable "Enable device code authentication for
    Codex" in its security settings; otherwise the endpoint returns 404.
    """
    client = create_proxy_client("OpenAI Codex", proxy)
    try:
        resp = await client.post(
            CODEX_DEVICE_USERCODE_URL,
            json={"client_id": CODEX_OAUTH_CLIENT_ID},
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if resp.status_code == 404:
            raise DeviceAuthError(
                "Device code login is not enabled for this ChatGPT account.",
                code="device_login_disabled",
            )
        resp.raise_for_status()
        data = resp.json()
    finally:
        await client.aclose()
    device_auth_id = data["device_auth_id"]
    user_code = data.get("user_code") or data.get("usercode")
    if not user_code:
        raise DeviceAuthError(
            "OpenAI returned no user code.", code="device_code_missing"
        )
    interval = int(data.get("interval", 5))
    return device_auth_id, user_code, interval


async def poll_device_authorization(
    device_auth_id: str,
    user_code: str,
    interval: int,
    proxy: str | None = None,
    timeout_seconds: int = CODEX_DEVICE_LOGIN_TIMEOUT,
) -> tuple[str, str]:
    """Poll until the user authorizes; returns ``(authorization_code, code_verifier)``.

    403 and 404 mean the authorization is still pending. Raises
    ``DeviceAuthTimeout`` once the code expires.
    """
    client = create_proxy_client("OpenAI Codex", proxy)
    deadline = time.monotonic() + timeout_seconds
    delay = max(float(interval), 0.01)
    failures = 0
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(min(delay, max(0, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    resp = await client.post(
                        CODEX_DEVICE_TOKEN_URL,
                        json={"device_auth_id": device_auth_id, "user_code": user_code},
                        headers={"Accept": "application/json"},
                        timeout=min(30, remaining),
                    )
            except Exception as exc:  # noqa: BLE001 - classify network failures safely
                if not is_connection_error(exc):
                    raise DeviceAuthError(
                        "Device login polling failed.", code="device_poll_failed"
                    ) from None
                failures += 1
                delay = max(float(interval), min(2 ** min(failures, 6), 60))
                logger.warning(
                    "Codex device login poll failed; retrying: %s",
                    safe_error_summary(exc),
                )
                continue
            if resp.status_code == 200:
                data = resp.json()
                return data["authorization_code"], data["code_verifier"]
            if resp.status_code in (403, 404):
                failures = 0
                delay = max(float(interval), 0.01)
                continue  # Not authorized yet.
            if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                failures += 1
                delay = _poll_retry_delay(
                    resp, max(float(interval), min(2 ** min(failures, 6), 60))
                )
                logger.warning(
                    "Codex device login poll failed; retrying: status=%s",
                    resp.status_code,
                )
                continue
            raise DeviceAuthError(
                f"Device login polling failed: HTTP {resp.status_code}",
                code="device_poll_failed",
            )
    finally:
        await client.aclose()
    raise DeviceAuthTimeout("The device code expired before authorization.")


async def exchange_authorization_code(
    authorization_code: str,
    code_verifier: str,
    proxy: str | None = None,
) -> dict:
    """Exchange the authorization code for the raw token payload."""
    client = create_proxy_client("OpenAI Codex", proxy)
    try:
        resp = await client.post(
            CODEX_OAUTH_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CODEX_OAUTH_CLIENT_ID,
                "code": authorization_code,
                "code_verifier": code_verifier,
                "redirect_uri": CODEX_OAUTH_REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp.raise_for_status()
        return resp.json()
    finally:
        await client.aclose()


async def fetch_rate_limits(
    access_token: str,
    account_id: str = "",
    proxy: str | None = None,
    user_agent: str = "",
    originator: str = DEFAULT_ORIGINATOR,
) -> dict:
    """Query the ChatGPT subscription allowance (GET /wham/usage).

    Returns ``{"allowed": bool, "limit_reached": bool, "windows": [...]}``; each
    window has ``used_percent``, ``label_seconds``, ``reset_after_seconds`` and
    ``reset_at``. The backend returns ``rate_limit.primary_window`` and
    ``secondary_window`` with ``used_percent``; the older ``rate_limits.codex[]``
    shape with ``usage_in_seconds``/``limit_in_seconds`` is still accepted.
    """
    user_agent = resolve_user_agent(user_agent)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "originator": originator or DEFAULT_ORIGINATOR,
        "User-Agent": user_agent,
        "version": client_version_header(user_agent),
        "Accept": "application/json",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    client = create_proxy_client("OpenAI Codex", proxy)
    try:
        resp = await client.get(CODEX_USAGE_URL, headers=headers, timeout=15)
        try:
            resp.raise_for_status()
        except HTTPStatusError as exc:
            # A plain 403 (Cloudflare, region) says nothing about the token.
            if classify_codex_error(exc) == "credential":
                raise CredentialExpiredError() from exc
            raise
        data = resp.json()
    finally:
        await client.aclose()
    return _parse_usage_payload(data)


def _parse_usage_payload(data: Any) -> dict:
    allowed = True
    limit_reached = False
    windows: list[dict] = []
    rate_limit = data.get("rate_limit") if isinstance(data, dict) else None
    if isinstance(rate_limit, dict):
        allowed = bool(rate_limit.get("allowed", True))
        limit_reached = bool(rate_limit.get("limit_reached", False))
        for window in ("primary_window", "secondary_window"):
            item = rate_limit.get(window)
            if isinstance(item, dict):
                used = item.get("used_percent")
                if (
                    isinstance(used, bool)
                    or not isinstance(used, (int, float))
                    or not math.isfinite(used)
                ):
                    used = None
                windows.append(
                    {
                        "label_seconds": item.get("limit_window_seconds"),
                        "used_percent": float(used) if used is not None else None,
                        "reset_after_seconds": item.get("reset_after_seconds"),
                        "reset_at": item.get("reset_at"),
                    }
                )
    # Older /wham/usage shape: rate_limits.codex[].{usage_in_seconds,
    # limit_in_seconds, resets_in_seconds}
    if not windows and isinstance(data, dict):
        codex = data.get("rate_limits")
        if isinstance(codex, dict):
            codex = codex.get("codex")
        if isinstance(codex, list):
            for item in codex:
                if not isinstance(item, dict):
                    continue
                limit_s = item.get("limit_in_seconds")
                usage_s = item.get("usage_in_seconds")
                if (
                    not isinstance(limit_s, bool)
                    and isinstance(limit_s, (int, float))
                    and math.isfinite(limit_s)
                    and limit_s > 0
                ):
                    used = None
                    if (
                        not isinstance(usage_s, bool)
                        and isinstance(usage_s, (int, float))
                        and math.isfinite(usage_s)
                    ):
                        used = min(100.0, max(0.0, usage_s / limit_s * 100))
                    windows.append(
                        {
                            "label_seconds": int(limit_s),
                            "used_percent": used,
                            "reset_after_seconds": item.get("resets_in_seconds"),
                            "reset_at": None,
                        }
                    )
    return {
        "allowed": allowed,
        "limit_reached": limit_reached,
        "windows": windows,
        "plan_type": (
            data.get("plan_type")
            if isinstance(data, dict)
            and data.get("plan_type")
            in ("free", "go", "plus", "pro", "team", "business", "enterprise", "edu")
            else None
        ),
    }


def _is_codex_limit_name(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower().replace("-", "_")
    return not normalized or normalized == "codex"


def _coerce_finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            number = float(stripped)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _parse_passive_window(
    used: Any,
    window_minutes: Any,
    reset_at: Any,
    reset_after: Any,
    *,
    now: float,
) -> dict[str, Any] | None:
    used_percent = _coerce_finite_number(used)
    minutes = _coerce_finite_number(window_minutes)
    if (
        used_percent is None
        or minutes is None
        or minutes <= 0
        or not minutes.is_integer()
    ):
        return None

    parsed_reset_at = _coerce_finite_number(reset_at)
    parsed_reset_after = _coerce_finite_number(reset_after)
    reset_after_seconds = (
        int(parsed_reset_after)
        if parsed_reset_after is not None and parsed_reset_after >= 0
        else None
    )
    if parsed_reset_at is not None and parsed_reset_at > 0:
        reset_at_ts: int | None = int(parsed_reset_at)
    elif reset_after_seconds is not None:
        reset_at_ts = int(now + reset_after_seconds)
    else:
        reset_at_ts = None

    return {
        "label_seconds": int(minutes) * 60,
        "used_percent": used_percent,
        "reset_after_seconds": reset_after_seconds,
        "reset_at": reset_at_ts,
    }


def _header_get(headers: Any, name: str) -> Any:
    if hasattr(headers, "get"):
        value = headers.get(name)
        if value is not None:
            return value
    if isinstance(headers, dict):
        target = name.lower()
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == target:
                return value
    return None


def _event_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def parse_rate_limit_headers(
    headers: Any, *, now: float | None = None
) -> list[dict[str, Any]]:
    """Extract account-level Codex rate-limit windows from response headers."""
    if headers is None:
        return []
    if not _is_codex_limit_name(_header_get(headers, "x-codex-active-limit")):
        return []
    current_time = time.time() if now is None else now
    windows: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        prefix = f"x-codex-{slot}-"
        window = _parse_passive_window(
            _header_get(headers, f"{prefix}used-percent"),
            _header_get(headers, f"{prefix}window-minutes"),
            _header_get(headers, f"{prefix}reset-at"),
            _header_get(headers, f"{prefix}reset-after-seconds"),
            now=current_time,
        )
        if window is not None:
            windows.append(window)
    return windows


def parse_rate_limit_event(
    event: Any, *, now: float | None = None
) -> list[dict[str, Any]]:
    """Extract account-level Codex windows from a ``codex.rate_limits`` event."""
    if _event_field(event, "type") != "codex.rate_limits":
        return []
    if not _is_codex_limit_name(_event_field(event, "metered_limit_name")):
        return []
    rate_limits = _event_field(event, "rate_limits")
    if rate_limits is None:
        return []
    current_time = time.time() if now is None else now
    windows: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        item = _event_field(rate_limits, slot)
        if item is None:
            continue
        window = _parse_passive_window(
            _event_field(item, "used_percent"),
            _event_field(item, "window_minutes"),
            _event_field(item, "reset_at"),
            _event_field(item, "reset_after_seconds"),
            now=current_time,
        )
        if window is not None:
            windows.append(window)
    return windows


def build_credentials(
    access_token: str,
    refresh_token: str,
    expires_in: int,
) -> dict:
    """Build the stored credential record from a login or refresh result."""
    return {
        "schema_version": 1,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires": int(time.time()) + int(expires_in),
        "account_id": token_account_id(access_token),
    }
