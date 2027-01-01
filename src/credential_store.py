"""Source-scoped OAuth credential coordination for the OpenAI provider."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

# Keep direct connections distinct from environment-based routes in cache keys.
DIRECT_PROXY = "direct://"

_CREDENTIAL_SCHEMA_VERSION = 1
# Stored credential records start with this marker once encrypted at rest.
SEALED_PREFIX = "enc:v1:"


class CredentialSealer(Protocol):
    def seal(self, text: str) -> str: ...

    def open(self, value: str) -> str: ...


class CredentialError(RuntimeError):
    """Base error for safe, user-actionable credential failures.

    ``code`` is a stable identifier the Plugin View translates; the message is
    English detail for logs and API callers.
    """

    code = "credential_error"

    def __init__(self, *args: object, code: str | None = None) -> None:
        super().__init__(*args)
        if code is not None:
            self.code = code


class CredentialSourceError(CredentialError):
    """The configured provider source cannot safely be used."""

    code = "invalid_source"


class ProviderDisabledError(CredentialSourceError):
    """The source is disabled for new inference attempts."""

    code = "provider_disabled"


class CredentialSchemaError(CredentialError):
    """The persisted credential record has an unsupported schema."""

    code = "invalid_credentials"


class CredentialsNotConfiguredError(CredentialError):
    """The provider source has no usable access token."""

    code = "not_logged_in"


class ReauthenticationRequiredError(CredentialError):
    """The stored credentials cannot be refreshed safely."""

    code = "reauth_required"

    def __init__(
        self, *args: object, credential_origin: str = "plugin", code: str | None = None
    ) -> None:
        super().__init__(*args, code=code)
        self.credential_origin = credential_origin


class CredentialRefreshError(CredentialError):
    """A refresh failed without proving that the credentials are invalid."""

    code = "refresh_failed"


class CredentialPersistenceError(CredentialError):
    """A refreshed credential could not be confirmed in persistent config."""

    code = "save_failed"


class CredentialCooldownError(CredentialError):
    """The subscription source is temporarily cooling down."""

    code = "cooling"

    def __init__(
        self,
        cooldown_until: int | None,
        reason: str | None = None,
    ) -> None:
        self.cooldown_until = cooldown_until
        self.reason = reason or "usage_limit_reached"
        super().__init__("The OpenAI subscription is temporarily unavailable.")


class ServiceTierUnsupportedError(CredentialError):
    """The upstream rejected the configured response speed tier for this account/model."""

    code = "service_tier_unsupported"

    def __init__(
        self,
        *,
        account_name: str,
        model: str,
        service_tier: str,
    ) -> None:
        self.account_name = account_name
        self.model = model
        self.service_tier = service_tier
        super().__init__(
            f'Account "{account_name}" does not support {service_tier} '
            f"response speed with model {model}."
        )


@dataclass(frozen=True, slots=True)
class CredentialSnapshot:
    """An immutable source-scoped view of OAuth credentials."""

    source_id: str
    access_token: str
    refresh_token: str
    expires: int | None
    account_id: str
    cooldown_until: int | None
    cooldown_reason: str | None
    credential_origin: str = "plugin"

    _login_digest: bytes | None = field(
        default=None, init=False, compare=False, repr=False
    )

    @property
    def login_fields(self) -> tuple[str, str, str, str]:
        return (
            self.credential_origin,
            self.account_id,
            self.access_token,
            self.refresh_token,
        )

    @property
    def login_digest(self) -> bytes:
        # The cache is local to this immutable snapshot. replace() starts fresh.
        cached = self._login_digest
        if cached is None:
            cached = hashlib.sha256(
                json.dumps(
                    self.login_fields,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).digest()
            object.__setattr__(self, "_login_digest", cached)
        return cached

    def is_access_token_expired(self, now: float | None = None) -> bool:
        return self.expires is not None and self.expires <= (now or time.time())

    def is_cooling_down(self, now: float | None = None) -> bool:
        return self.cooldown_until is not None and self.cooldown_until > (
            now or time.time()
        )


@dataclass(frozen=True, slots=True)
class CredentialStatus:
    """A non-sensitive account status for commands and the Plugin Page."""

    state: str
    cooldown_until: int | None = None
    cooldown_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"status": self.state}
        if self.cooldown_until is not None:
            result["cooldown_until"] = self.cooldown_until
        if self.cooldown_reason:
            result["cooldown_reason"] = self.cooldown_reason
        return result


RefreshCredentials = Callable[[dict[str, Any], str | None], Awaitable[dict[str, Any]]]
UsageFetcher = Callable[[CredentialSnapshot], Awaitable[dict[str, Any]]]
DefaultSourceFactory = Callable[[], dict[str, Any]]


AUTH_CLAIM = "https://api.openai.com/auth"
PROFILE_CLAIM = "https://api.openai.com/profile"


def jwt_claims(token: Any) -> dict[str, Any]:
    """Decode a JWT payload without verifying it; empty for anything else."""
    if not isinstance(token, str):
        return {}
    try:
        payload = token.split(".")[1]
        decoded = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (ValueError, IndexError, UnicodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def token_account_id(token: Any) -> str:
    """Read the ChatGPT account ID; older tokens carry it as a flat claim."""
    claims = jwt_claims(token)
    auth = claims.get(AUTH_CLAIM)
    if isinstance(auth, dict):
        value = auth.get("chatgpt_account_id")
        if isinstance(value, str) and value:
            return value
    value = claims.get(f"{AUTH_CLAIM}.chatgpt_account_id")
    return value if isinstance(value, str) else ""


def token_email(token: Any) -> str:
    """Read the ChatGPT account email from an access token, if present."""
    profile = jwt_claims(token).get(PROFILE_CLAIM)
    email = profile.get("email") if isinstance(profile, dict) else None
    return email.strip() if isinstance(email, str) else ""


_PLAN_TYPES = frozenset(
    {"free", "go", "plus", "pro", "team", "business", "enterprise", "edu"}
)


def token_plan_type(token: Any) -> str | None:
    """Read the ChatGPT subscription plan type from an access token, if known."""
    auth = jwt_claims(token).get(AUTH_CLAIM)
    if not isinstance(auth, dict):
        return None
    plan = auth.get("chatgpt_plan_type")
    if isinstance(plan, str):
        normalized = plan.strip().lower()
        if normalized in _PLAN_TYPES:
            return normalized
    return None


def _as_string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _as_timestamp(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _looks_like_access_token(value: str) -> bool:
    return value.startswith("sk-") or value.count(".") >= 2


def is_sealed(raw: Any) -> bool:
    return isinstance(raw, str) and raw.strip().startswith(SEALED_PREFIX)


def parse_credentials(
    raw: Any, sealer: CredentialSealer | None = None
) -> dict[str, Any]:
    """Read a sealed, legacy or schema-v1 credential record without mutating it."""
    if isinstance(raw, list):
        raw = raw[0] if raw else ""

    if isinstance(raw, dict):
        parsed = dict(raw)
    elif isinstance(raw, str) and raw.strip():
        value = raw.strip()
        if value.startswith(SEALED_PREFIX):
            if sealer is None:
                raise CredentialSchemaError("The stored OpenAI credential is sealed.")
            value = sealer.open(value)
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            if _looks_like_access_token(value):
                return {"access_token": value}
            raise CredentialSchemaError("The stored OpenAI credential is invalid.")
        if not isinstance(decoded, dict):
            raise CredentialSchemaError("The stored OpenAI credential is invalid.")
        parsed = dict(decoded)
    else:
        return {}

    schema_version = parsed.get("schema_version")
    if schema_version is not None and schema_version != _CREDENTIAL_SCHEMA_VERSION:
        raise CredentialSchemaError(
            "The stored OpenAI credential schema is unsupported."
        )
    return parsed


def normalize_credentials(creds: dict[str, Any]) -> dict[str, Any]:
    """Produce the current durable credential schema from legacy input."""
    schema_version = creds.get("schema_version")
    if schema_version is not None and schema_version != _CREDENTIAL_SCHEMA_VERSION:
        raise CredentialSchemaError(
            "The stored OpenAI credential schema is unsupported."
        )

    normalized: dict[str, Any] = {
        "schema_version": _CREDENTIAL_SCHEMA_VERSION,
        "access_token": _as_string(creds.get("access_token")),
        "refresh_token": _as_string(creds.get("refresh_token")),
        "account_id": _as_string(creds.get("account_id")),
    }
    expires = _as_timestamp(creds.get("expires"))
    if expires is not None:
        normalized["expires"] = expires
    cooldown_until = _as_timestamp(creds.get("cooldown_until"))
    if cooldown_until is not None:
        normalized["cooldown_until"] = cooldown_until
    cooldown_reason = _as_string(creds.get("cooldown_reason"))
    if cooldown_reason:
        normalized["cooldown_reason"] = cooldown_reason
    return normalized


def dump_credentials(
    creds: dict[str, Any], sealer: CredentialSealer | None = None
) -> str:
    """Serialize the canonical durable credential record, sealed when possible."""
    text = json.dumps(normalize_credentials(creds), ensure_ascii=False)
    return sealer.seal(text) if sealer is not None else text


def subscription_gateway(
    conf: dict[str, Any], provider_type: str
) -> dict[str, Any] | None:
    """Find the single framework source that owns the plugin account records."""
    sources = conf.get("provider_sources", [])
    if not isinstance(sources, list):
        raise CredentialSourceError("The provider source configuration is invalid.")
    return next(
        (
            s
            for s in sources
            if isinstance(s, dict)
            and s.get("type") == provider_type
            and s.get("oauth_gateway") is True
        ),
        None,
    )


def account_sources(conf: dict[str, Any], provider_type: str) -> Any:
    gateway = subscription_gateway(conf, provider_type)
    return (
        gateway.get("oauth_accounts", [])
        if gateway is not None
        else conf.get("provider_sources", [])
    )


def find_source(
    conf: dict[str, Any],
    source_id: str,
    provider_type: str,
) -> dict[str, Any] | None:
    """Find one provider source by its exact ID and expected type."""
    sources = account_sources(conf, provider_type)
    if not isinstance(sources, list):
        raise CredentialSourceError("The provider source configuration is invalid.")
    matches: list[dict[str, Any]] = []
    for source in sources:
        if not isinstance(source, dict) or source.get("id") != source_id:
            continue
        if source.get("type") != provider_type:
            raise CredentialSourceError(
                "The configured provider source has a different type."
            )
        matches.append(source)
    if len(matches) > 1:
        raise CredentialSourceError("The configured provider source ID is ambiguous.")
    return matches[0] if matches else None


def credentials_match(left: CredentialSnapshot, right: CredentialSnapshot) -> bool:
    """Compare fields that establish whether two records are the same login."""
    return (
        left.access_token == right.access_token
        and left.refresh_token == right.refresh_token
        and left.account_id == right.account_id
        and left.expires == right.expires
        and left.cooldown_until == right.cooldown_until
        and left.cooldown_reason == right.cooldown_reason
    )


@dataclass
class _UsageCache:
    authoritative: dict[str, Any] | None = None
    expires_at: float = 0
    passive: dict[int, tuple[float, dict[str, Any]]] = field(default_factory=dict)
    plan_type: str | None = None

    def display(self, now: float) -> dict[str, Any] | None:
        active = self.authoritative if now < self.expires_at else None
        # Cooldown decisions must use the exact windows of the authoritative denial.
        if active is not None and (
            active.get("limit_reached") or active.get("allowed") is False
        ):
            return deepcopy(active)
        self.passive = {
            label: row for label, row in self.passive.items() if row[0] > now
        }
        if not self.passive:
            return deepcopy(active)
        result: dict[str, Any] = (
            deepcopy(active)
            if active is not None
            else {"allowed": True, "limit_reached": False, "plan_type": self.plan_type}
        )
        if result.get("plan_type") is None:
            result["plan_type"] = self.plan_type
        windows = result.setdefault("windows", [])
        by_label = {row.get("label_seconds"): row for row in windows}
        for label, (_, reading) in self.passive.items():
            if label in by_label:
                by_label[label].update(
                    {k: v for k, v in reading.items() if v is not None}
                )
            else:
                windows.append(dict(reading))
        return result


class CredentialCoordinator:
    """Coordinate source-scoped OAuth refresh, persistence, and health state."""

    def __init__(
        self,
        config_manager: Any,
        *,
        provider_type: str,
        default_source_id: str,
        default_source_factory: DefaultSourceFactory,
        refresh_credentials: RefreshCredentials,
        refresh_skew_seconds: int = 120,
        usage_cache_ttl_seconds: int = 30,
    ) -> None:
        self._config_manager = config_manager
        self._proxy_override: str | None = ""
        self.provider_type = provider_type
        self.default_source_id = default_source_id
        self.default_source_factory = default_source_factory
        self._refresh_credentials = refresh_credentials
        self._refresh_skew_seconds = refresh_skew_seconds
        self._usage_cache_ttl_seconds = usage_cache_ttl_seconds
        self._source_locks: dict[str, asyncio.Lock] = {}
        self._usage_queries: dict[
            tuple[str, str, str], asyncio.Task[dict[str, Any]]
        ] = {}
        self._states: dict[str, CredentialStatus] = {}
        self._usage_cache: dict[str, _UsageCache] = {}
        self.sealer: CredentialSealer | None = None
        self.check_write: Callable[[], None] | None = None

    def ensure_writable(self) -> None:
        """Recheck host compatibility for operations retained across a reload."""
        if self.check_write is not None:
            self.check_write()

    @property
    def config_manager(self) -> Any:
        """Return the configuration manager this coordinator belongs to."""
        return self._config_manager

    def update_refresh_credentials(
        self, refresh_credentials: RefreshCredentials
    ) -> None:
        """Refresh the callback after a plugin module hot reload."""
        self._refresh_credentials = refresh_credentials

    def forget(self, source_id: str) -> None:
        """Drop cached health and quota for a replaced or removed login."""
        self._states.pop(source_id, None)
        self._usage_cache.pop(source_id, None)

    def config(self) -> Any:
        if self._config_manager is None:
            raise CredentialSourceError(
                "The AstrBot configuration manager is unavailable."
            )
        conf = getattr(self._config_manager, "default_conf", None)
        if conf is None:
            raise CredentialSourceError(
                "The AstrBot configuration manager is unavailable."
            )
        return conf

    def source_lock(self, source_id: str) -> asyncio.Lock:
        return self._source_locks.setdefault(source_id, asyncio.Lock())

    def source(self, source_id: str) -> dict[str, Any]:
        source = find_source(self.config(), source_id, self.provider_type)
        if source is None:
            raise CredentialSourceError(
                "The configured OpenAI provider source was not found.",
                code="provider_not_found",
            )
        return source

    def _snapshot_from_source(
        self,
        source_id: str,
        source: dict[str, Any],
    ) -> CredentialSnapshot:
        creds = parse_credentials(source.get("key"), self.sealer)
        return CredentialSnapshot(
            source_id=source_id,
            access_token=_as_string(creds.get("access_token")),
            refresh_token=_as_string(creds.get("refresh_token")),
            expires=_as_timestamp(creds.get("expires")),
            account_id=_as_string(creds.get("account_id")),
            cooldown_until=_as_timestamp(creds.get("cooldown_until")),
            cooldown_reason=_as_string(creds.get("cooldown_reason")) or None,
        )

    def read_snapshot(self, source_id: str) -> CredentialSnapshot:
        return self._snapshot_from_source(source_id, self.source(source_id))

    @staticmethod
    def proxy_override(mode: str, address: str) -> str | None:
        """Return None for invalid settings so requests cannot fall back to direct."""
        if mode == "inherit":
            return ""
        if mode == "direct":
            return DIRECT_PROXY
        value = _as_string(address).strip()
        if mode != "custom" or any(c.isspace() for c in value):
            return None
        try:
            url = urlsplit(value)
            if (
                url.scheme in {"http", "https"}
                and url.hostname
                and url.port != 0
                and url.path in {"", "/"}
                and not url.query
                and not url.fragment
            ):
                return value
        except ValueError:
            return None
        return None

    def configure_proxy(self, mode: str, address: str) -> None:
        self._proxy_override = self.proxy_override(mode, address)

    def effective_proxy(self, source: dict[str, Any] | None = None) -> str:
        """New logins have no account yet, so they inherit the gateway directly."""
        if self._proxy_override is None:
            raise CredentialError(
                "Invalid plugin proxy. Configure an HTTP or HTTPS proxy URL.",
                code="invalid_proxy",
            )
        if self._proxy_override:
            return self._proxy_override
        gateway = subscription_gateway(self.config(), self.provider_type) or {}
        return _as_string((source or {}).get("proxy") or gateway.get("proxy"))

    def source_settings(self, source_id: str | None = None) -> dict[str, str]:
        """Return only non-secret source settings required by control-plane calls."""
        source = self.source(source_id or self.default_source_id)
        return {
            "proxy": self.effective_proxy(source),
            "originator": _as_string(source.get("originator")),
            "user_agent": _as_string(source.get("user_agent")),
        }

    def _needs_refresh(
        self,
        snapshot: CredentialSnapshot,
        *,
        force_refresh: bool,
    ) -> bool:
        if not snapshot.refresh_token:
            return False
        if force_refresh:
            return True
        if snapshot.expires is None:
            return True
        return snapshot.expires <= time.time() + self._refresh_skew_seconds

    async def _persist(
        self,
        source_id: str,
        source: dict[str, Any],
        creds: dict[str, Any],
    ) -> CredentialSnapshot:
        self.ensure_writable()
        source["key"] = dump_credentials(creds, self.sealer)
        committed = await self.config().save_config_async()
        persisted = self._snapshot_from_source(source_id, self.source(source_id))
        expected = self._snapshot_from_source(
            source_id, {"key": normalize_credentials(creds)}
        )
        if not credentials_match(persisted, expected):
            if committed is False:
                raise CredentialPersistenceError(
                    "The refreshed OpenAI credential could not be saved safely."
                )
            raise CredentialPersistenceError(
                "The refreshed OpenAI credential could not be confirmed after saving."
            )
        return persisted

    async def get_snapshot(
        self,
        source_id: str | None = None,
        *,
        force_refresh: bool = False,
        check_cooldown: bool = True,
        validate_snapshot: Callable[[CredentialSnapshot], None] | None = None,
    ) -> CredentialSnapshot:
        """Return a current source snapshot, refreshing it once when needed."""
        resolved_source_id = source_id or self.default_source_id
        snapshot = self.read_snapshot(resolved_source_id)
        if validate_snapshot is not None:
            validate_snapshot(snapshot)
        if not snapshot.access_token:
            self._states[resolved_source_id] = CredentialStatus("not_logged_in")
            raise CredentialsNotConfiguredError(
                "OpenAI credentials are not configured."
            )
        if check_cooldown and snapshot.is_cooling_down():
            status = CredentialStatus(
                "cooling",
                snapshot.cooldown_until,
                snapshot.cooldown_reason,
            )
            self._states[resolved_source_id] = status
            raise CredentialCooldownError(
                snapshot.cooldown_until,
                snapshot.cooldown_reason,
            )
        if not self._needs_refresh(snapshot, force_refresh=force_refresh):
            self._states[resolved_source_id] = CredentialStatus("ready")
            return snapshot

        async with self.source_lock(resolved_source_id):
            snapshot = self.read_snapshot(resolved_source_id)
            if validate_snapshot is not None:
                validate_snapshot(snapshot)
            if check_cooldown and snapshot.is_cooling_down():
                status = CredentialStatus(
                    "cooling",
                    snapshot.cooldown_until,
                    snapshot.cooldown_reason,
                )
                self._states[resolved_source_id] = status
                raise CredentialCooldownError(
                    snapshot.cooldown_until,
                    snapshot.cooldown_reason,
                )
            if not self._needs_refresh(snapshot, force_refresh=force_refresh):
                self._states[resolved_source_id] = CredentialStatus("ready")
                return snapshot
            if not snapshot.refresh_token:
                if snapshot.is_access_token_expired() or force_refresh:
                    self._states[resolved_source_id] = CredentialStatus(
                        "reauth_required"
                    )
                    raise ReauthenticationRequiredError(
                        "OpenAI credentials require reauthorization."
                    )
                self._states[resolved_source_id] = CredentialStatus("ready")
                return snapshot

            self.ensure_writable()
            source = self.source(resolved_source_id)
            self._states[resolved_source_id] = CredentialStatus("refreshing")
            try:
                refreshed = await self._refresh_credentials(
                    {
                        "access_token": snapshot.access_token,
                        "refresh_token": snapshot.refresh_token,
                        "expires": snapshot.expires,
                        "account_id": snapshot.account_id,
                    },
                    self.source_settings(resolved_source_id)["proxy"] or None,
                )
            except Exception as exc:  # noqa: BLE001 - sanitize refresh callback failures
                if not snapshot.is_access_token_expired() and not force_refresh:
                    self._states[resolved_source_id] = CredentialStatus("degraded")
                    return snapshot
                if isinstance(exc, ReauthenticationRequiredError):
                    self._states[resolved_source_id] = CredentialStatus(
                        "reauth_required"
                    )
                    raise ReauthenticationRequiredError(
                        "OpenAI credentials require reauthorization."
                    ) from None
                self._states[resolved_source_id] = CredentialStatus("degraded")
                raise CredentialRefreshError(
                    "OpenAI credential refresh failed. Retry the request."
                ) from None

            latest = self.read_snapshot(resolved_source_id)
            if (
                latest.access_token != snapshot.access_token
                or latest.refresh_token != snapshot.refresh_token
            ):
                self._states[resolved_source_id] = CredentialStatus("ready")
                return latest

            persisted = await self._persist(resolved_source_id, source, refreshed)
            self._states[resolved_source_id] = CredentialStatus("ready")
            self._usage_cache.pop(resolved_source_id, None)
            return persisted

    async def mark_cooling(
        self,
        source_id: str | None,
        cooldown_until: int | None,
        *,
        reason: str = "usage_limit_reached",
        expected_access_token: str | None = None,
    ) -> CredentialSnapshot:
        """Persist a subscription cooldown without overwriting a newer login."""
        resolved_source_id = source_id or self.default_source_id
        async with self.source_lock(resolved_source_id):
            source = self.source(resolved_source_id)
            current = self._snapshot_from_source(resolved_source_id, source)
            if expected_access_token and current.access_token != expected_access_token:
                return current
            creds = parse_credentials(source.get("key"), self.sealer)
            if cooldown_until is not None:
                creds["cooldown_until"] = cooldown_until
            else:
                creds.pop("cooldown_until", None)
            creds["cooldown_reason"] = reason
            persisted = await self._persist(resolved_source_id, source, creds)
            self._states[resolved_source_id] = CredentialStatus(
                "cooling",
                persisted.cooldown_until,
                persisted.cooldown_reason,
            )
            return persisted

    async def get_usage(
        self,
        source_id: str | None,
        fetch_usage: UsageFetcher,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch usage with source-scoped single-flight and a short cache."""
        resolved_source_id = source_id or self.default_source_id
        cached = self._usage_cache.get(resolved_source_id)
        if cached is not None and not force_refresh:
            reading = cached.display(time.monotonic())
            if reading is not None:
                return reading

        snapshot = await self.get_snapshot(resolved_source_id, check_cooldown=False)
        key = (resolved_source_id, snapshot.credential_origin, snapshot.access_token)
        pending = self._usage_queries.get(key)
        if pending is None:

            async def fetch() -> dict[str, Any]:
                try:
                    usage = await fetch_usage(snapshot)
                    self._usage_cache[resolved_source_id] = _UsageCache(
                        authoritative=deepcopy(usage),
                        expires_at=time.monotonic() + self._usage_cache_ttl_seconds,
                    )
                    return usage
                finally:
                    self._usage_queries.pop(key, None)

            pending = asyncio.create_task(fetch())
            self._usage_queries[key] = pending
            # A cancelled waiter must not cancel the shared request or leave an
            # unobserved exception if it was the last consumer.
            pending.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        return deepcopy(await asyncio.shield(pending))

    def record_passive_usage(
        self,
        source_id: str | None,
        windows: list[dict[str, Any]],
        *,
        expected_access_token: str | None = None,
        expected_account_id: str | None = None,
        expected_origin: str | None = None,
    ) -> bool:
        """Merge passive chat rate-limit windows into the display cache.

        Passive readings never mark an account as cooling; only explicit 429
        handling or authoritative ``/wham/usage`` checks persist cooldowns.
        """
        valid_windows: list[dict[str, Any]] = []
        for item in windows:
            if not isinstance(item, dict):
                continue
            label = item.get("label_seconds")
            used = item.get("used_percent")
            if (
                isinstance(label, bool)
                or not isinstance(label, int)
                or label <= 0
                or isinstance(used, bool)
                or not isinstance(used, (int, float))
                or not math.isfinite(used)
            ):
                continue
            entry: dict[str, Any] = {
                "label_seconds": label,
                "used_percent": float(used),
                "reset_after_seconds": item.get("reset_after_seconds"),
                "reset_at": item.get("reset_at"),
            }
            valid_windows.append(entry)
        if not valid_windows:
            return False

        resolved_source_id = source_id or self.default_source_id
        try:
            current = self.read_snapshot(resolved_source_id)
        except CredentialError:
            return False
        if not current.access_token:
            return False
        if expected_origin and current.credential_origin != expected_origin:
            return False
        if expected_account_id:
            if current.account_id != expected_account_id:
                return False
        elif expected_access_token and current.access_token != expected_access_token:
            return False

        cache = self._usage_cache.setdefault(resolved_source_id, _UsageCache())
        cache.plan_type = token_plan_type(current.access_token)
        now = time.monotonic()
        for incoming in valid_windows:
            label = incoming["label_seconds"]
            prior = cache.passive.get(label)
            if prior is not None and prior[0] > now:
                incoming = {
                    **prior[1],
                    **{k: v for k, v in incoming.items() if v is not None},
                }
            cache.passive[label] = (now + self._usage_cache_ttl_seconds, incoming)
        return True

    def status(self, source_id: str | None = None) -> CredentialStatus:
        """Return a safe state without requesting or exposing credentials."""
        resolved_source_id = source_id or self.default_source_id
        try:
            snapshot = self.read_snapshot(resolved_source_id)
        except CredentialSchemaError:
            return CredentialStatus("invalid")
        except CredentialSourceError:
            return CredentialStatus("not_logged_in")
        if not snapshot.access_token:
            return CredentialStatus("not_logged_in")
        if snapshot.is_cooling_down():
            return CredentialStatus(
                "cooling",
                snapshot.cooldown_until,
                snapshot.cooldown_reason,
            )
        return self._states.get(resolved_source_id, CredentialStatus("ready"))
