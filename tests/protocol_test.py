"""Fixture-style protocol compatibility tests for OpenAI Codex control APIs."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

REPO_ROOT = os.path.abspath(
    os.environ.get("ASTRBOT_ROOT")
    or os.path.join(os.path.dirname(__file__), "..", "..", "AstrBot")
)
sys.path.insert(0, REPO_ROOT)
os.chdir(REPO_ROOT)

oauth = importlib.import_module("data.plugins.astrbot_plugin_openai_oauth.src.oauth")
plugin = importlib.import_module("data.plugins.astrbot_plugin_openai_oauth.main")
codex_request = importlib.import_module(f"{plugin.__package__}.src.codex_request")
usage_service = importlib.import_module(f"{plugin.__package__}.src.usage")
messages = importlib.import_module(f"{plugin.__package__}.src.messages")

FAILED: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILED.append(message)


class _Response:
    def __init__(self, status_code: int, payload=None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, response: _Response) -> None:
        self.response = response
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    async def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    async def aclose(self) -> None:
        self.closed = True


def test_models() -> None:
    print("=== Models protocol ===")
    client = _Client(
        _Response(
            200,
            {"data": [{"slug": "gpt-model-a"}, {"id": "gpt-model-b"}]},
        )
    )
    original = oauth.create_proxy_client
    oauth.create_proxy_client = lambda *_args, **_kwargs: client
    try:
        models = asyncio.run(
            oauth.fetch_models(
                "test-jwt-redacted.redacted.redacted",
                "user-redacted",
                "http://proxy.example:8080",
                "originator-test",
                "agent-test",
            )
        )
    finally:
        oauth.create_proxy_client = original
    url, kwargs = client.calls[0]
    check(models == ["gpt-model-a", "gpt-model-b"], "new model schema is normalized")
    check(
        oauth.extract_model_ids(
            {
                "models": [
                    {"slug": "gpt-late", "display_name": "Late", "priority": 9},
                    {"slug": "gpt-hidden", "visibility": "hide", "priority": 0},
                    {"slug": "gpt-main", "name": "GPT Main", "id": "x", "priority": 1},
                    {"name": "named-only"},
                    {"slug": "gpt-main", "priority": 2},
                ]
            }
        )
        == ["gpt-main", "gpt-late", "named-only"],
        "each catalog entry contributes one visible ID in priority order",
    )
    check(url.endswith("/models"), "models endpoint is stable")
    check(
        kwargs["params"] == {"client_version": oauth.codex_client_version()},
        "catalog query names the Codex client version",
    )
    check(
        kwargs["headers"]["version"] == oauth.codex_client_version(),
        "catalog request names the Codex version header",
    )
    check(
        kwargs["headers"]["originator"] == "originator-test", "originator is forwarded"
    )
    check(
        kwargs["headers"]["User-Agent"] == "agent-test",
        "source user agent is forwarded",
    )
    check(client.closed, "models client closes")


def test_client_identity() -> None:
    print("\n=== Codex client identity ===")

    legacy = "codex_cli_rs/0.0.0 (astrbot-plugin-openai-oauth)"
    with tempfile.TemporaryDirectory() as home:
        oauth.set_codex_home(home)
        try:
            default = oauth.default_user_agent()
            check(
                default.startswith(f"codex_cli_rs/{oauth.CODEX_CLIENT_VERSION} ("),
                "default User-Agent names the built-in Codex version",
            )
            check(
                oauth.resolve_user_agent(legacy) == default,
                "the old placeholder User-Agent follows the current default",
            )
            check(oauth.resolve_user_agent("") == default, "empty uses the default")
            check(
                oauth.resolve_user_agent(" custom/1 ") == "custom/1",
                "a custom User-Agent is kept",
            )
            Path(home, "models_cache.json").write_text(
                json.dumps({"client_version": "99.1.0", "models": []})
            )
            oauth.set_codex_home(home)
            check(
                oauth.codex_client_version() == "99.1.0",
                "a newer local Codex catalog version is used",
            )
            check(
                oauth.client_version_header(oauth.resolve_user_agent(legacy))
                == "99.1.0",
                "the version header matches the User-Agent",
            )
            Path(home, "models_cache.json").write_text(
                json.dumps({"client_version": "0.1.0"})
            )
            oauth.set_codex_home(home)
            check(
                oauth.codex_client_version() == oauth.CODEX_CLIENT_VERSION,
                "an older local catalog version is ignored",
            )
        finally:
            oauth.set_codex_home(None)


async def test_published_version() -> None:
    registry_reply = {"version": "98.20.0"}
    registry_status = 200
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "registry.npmjs.org":
            return httpx.Response(registry_status, json=registry_reply)
        return httpx.Response(200, json={"models": [{"slug": "listed-model"}]})

    def client(_label, _proxy):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    with (
        tempfile.TemporaryDirectory() as home,
        patch.object(oauth, "_published_version", oauth.CODEX_CLIENT_VERSION),
        patch.object(oauth, "create_proxy_client", side_effect=client),
    ):
        oauth.set_codex_home(home)
        try:
            check(
                oauth.codex_client_version() == oauth.CODEX_CLIENT_VERSION,
                "cold start uses the built-in floor",
            )
            await oauth.refresh_published_version()
            req = requests[-1]
            check(
                str(req.url) == "https://registry.npmjs.org/@openai/codex/latest"
                and "authorization" not in req.headers
                and "chatgpt-account-id" not in req.headers,
                "version lookup only reads public npm metadata",
            )
            await oauth.fetch_models("test-token")
            req = requests[-1]
            check(
                req.url.params["client_version"] == req.headers["version"] == "98.20.0"
                and req.headers["User-Agent"].startswith("codex_cli_rs/98.20.0 "),
                "a fresh npm version reaches the query and headers while the local cache is warm",
            )
            for registry_status, registry_reply in [
                (503, {}),
                (200, {"version": "9.1.0-beta.1"}),
                (200, {"version": 12}),
                (200, []),
            ]:
                await oauth.refresh_published_version()
                check(
                    oauth.codex_client_version() == "98.20.0",
                    "unusable registry data preserves the last stable version",
                )
            Path(home, "models_cache.json").write_text(
                json.dumps({"client_version": "98.100.0"})
            )
            oauth.set_codex_home(home)
            check(
                oauth.codex_client_version() == "98.100.0",
                "a newer local version beats the npm version numerically",
            )
        finally:
            oauth.set_codex_home(None)


def test_model_reasoning_levels() -> None:
    print("\n=== Model reasoning levels ===")

    catalog = {
        "models": [
            {
                "slug": "gpt-levels",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "High"},
                    {"effort": "ultra"},
                    {"effort": ""},
                ],
            },
            {"slug": "gpt-unlisted"},
        ]
    }
    with tempfile.TemporaryDirectory() as home:
        oauth.set_codex_home(home)
        try:
            check(oauth.supported_efforts("gpt-levels") is None, "unknown before")
            oauth.remember_catalog(catalog)
            check(
                oauth.supported_efforts("gpt-levels") == ("low", "high", "max"),
                "catalog levels are normalized; Codex's ultra is max",
            )
            check(
                oauth.supported_efforts("gpt-unlisted") is None,
                "a model without listed levels is not restricted",
            )
            Path(home, "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-local",
                                "supported_reasoning_levels": [{"effort": "medium"}],
                                "service_tiers": [{"id": "priority"}],
                            },
                            {"slug": "gpt-empty", "service_tiers": []},
                            {"slug": "gpt-malformed", "service_tiers": [{"id": ""}]},
                        ]
                    }
                )
            )
            check(
                oauth.supported_efforts("gpt-local") == ("medium",),
                "local Codex's cached catalog fills in before the live one",
            )
            check(
                oauth.supported_service_tiers("gpt-local", use_local_cache=True)
                == ("priority",)
                and oauth.supported_service_tiers("gpt-local", use_local_cache=False)
                is None,
                "local models_cache.json is used only when confirmed for this account",
            )
            check(
                oauth.supported_service_tiers("gpt-empty", use_local_cache=True) == ()
                and oauth.supported_service_tiers("gpt-malformed", use_local_cache=True)
                is None
                and oauth.supported_service_tiers("gpt-missing", use_local_cache=True)
                is None,
                "explicit empty service_tiers is () while malformed/missing stays None",
            )
            oauth.remember_catalog(
                {
                    "models": [
                        {
                            "slug": "shared-model",
                            "service_tiers": [{"id": "priority"}, {"id": "ultrafast"}],
                        }
                    ]
                },
                account_id="acct-pro",
            )
            oauth.remember_catalog(
                {"models": [{"slug": "shared-model", "service_tiers": []}]},
                account_id="acct-plus",
            )
            check(
                oauth.supported_service_tiers("shared-model", account_id="acct-pro")
                == ("priority", "ultrafast")
                and oauth.supported_service_tiers(
                    "shared-model", account_id="acct-plus"
                )
                == (),
                "two accounts keep separate service_tier capabilities for the same model",
            )
            check(
                codex_request.resolve_service_tier(
                    "standard", ("priority", "ultrafast")
                )
                is None
                and codex_request.resolve_service_tier("priority", ("priority",))
                == "priority"
                and codex_request.resolve_service_tier("priority", ()) is None
                and codex_request.resolve_service_tier(
                    "ultrafast", ("priority", "ultrafast")
                )
                == "ultrafast"
                and codex_request.resolve_service_tier("ultrafast", ("priority",))
                == "priority"
                and codex_request.resolve_service_tier("ultrafast", ()) is None
                and codex_request.resolve_service_tier("priority", None) == "priority"
                and codex_request.resolve_service_tier("ultrafast", None)
                == "ultrafast",
                "resolve_service_tier implements the full B1 decision table",
            )
        finally:
            oauth._catalog_efforts.clear()
            oauth._catalog_service_tiers.clear()
            oauth.set_codex_home(None)


def test_chat_languages() -> None:
    print("\n=== Chat reply languages ===")
    catalog = messages._CATALOG
    check(
        all(set(catalog[language]) == set(catalog["zh-CN"]) for language in catalog),
        "every chat language has every reply",
    )
    check(set(catalog) == set(messages.LANGUAGES), "all offered languages exist")
    usage = {
        "windows": [{"label_seconds": 18000, "used_percent": 25}],
        "limit_reached": True,
    }
    moment = datetime(2026, 5, 6, 12, 30)
    now = datetime(2026, 5, 6, 10, 0)
    try:
        messages.set_language("en-US")
        check(not messages.is_auto(), "explicit language disables auto mode")
        english = usage_service.format_usage(usage)
        check(
            english.startswith("OpenAI subscription allowance:")
            and "5-hour window: 75% left" in english
            and "used up" in english,
            "English replies format the allowance",
        )
        messages.set_language("ja-JP")
        check("5時間枠：残り 75%" in usage_service.format_usage(usage), "Japanese")
        messages.set_language("unknown")
        check(messages.language() == "zh-CN", "unknown languages fall back to Chinese")
        check(
            "5小时窗口：剩余 75%" in usage_service.format_usage(usage),
            "Chinese stays the default",
        )

        # Session scoping and explicit lang overrides.
        with messages.use_language("en-US"):
            check(
                messages.language() == "en-US"
                and messages.text("search.sources") == "Sources:"
                and messages.format_datetime(moment, now) == "May 6 12:30",
                "use_language scopes text and datetime formatting",
            )
        check(
            messages.language() == "zh-CN",
            "use_language restores the previous language on exit",
        )
        check(
            messages.text("search.sources", lang="en-US") == "Sources:"
            and messages.format_datetime(moment, now, lang="ru-RU") == "6 мая 12:30",
            "explicit lang parameter overrides active language",
        )

        # Auto mode follows AstrBot's system locale when available.
        messages.set_language(messages.AUTO_LANGUAGE)
        check(
            messages.is_auto() and messages.language() == "zh-CN",
            "auto mode keeps Chinese as the base fallback",
        )

        class _AsyncLocaleContext:
            def __init__(self, locale_value: object) -> None:
                self.locale_value = locale_value
                self.calls: list[object] = []

            async def get_locale(self, umo: object = None) -> object:
                self.calls.append(umo)
                return self.locale_value

        class _SyncLocaleContext:
            def get_locale(self, umo: object = None) -> str:
                return "en"

        class _BrokenLocaleContext:
            async def get_locale(self, umo: object = None) -> str:
                raise RuntimeError("boom")

        async def verify_resolve() -> None:
            ctx_en = _AsyncLocaleContext("en-US")
            check(
                await messages.resolve_language(ctx_en, "webchat:Friend:u1") == "en-US"
                and ctx_en.calls == ["webchat:Friend:u1"],
                "auto mode resolves async get_locale(umo)",
            )
            check(
                await messages.resolve_language(_AsyncLocaleContext("zh-CN"), "u1")
                == "zh-CN",
                "auto mode resolves zh-CN from get_locale",
            )
            check(
                await messages.resolve_language(_SyncLocaleContext(), "u1") == "en-US",
                "auto mode supports sync get_locale and short locale tags",
            )
            check(
                await messages.resolve_language(_AsyncLocaleContext("fr-FR"), "u1")
                == "zh-CN",
                "auto mode falls back to Chinese for unsupported locales",
            )
            check(
                await messages.resolve_language(object(), "u1") == "zh-CN",
                "auto mode falls back when host lacks get_locale",
            )
            check(
                await messages.resolve_language(_BrokenLocaleContext(), "u1")
                == "zh-CN",
                "auto mode falls back when get_locale raises",
            )
            messages.set_language("ja-JP")
            check(
                await messages.resolve_language(ctx_en, "u1") == "ja-JP",
                "explicit chat_language ignores get_locale",
            )

        asyncio.run(verify_resolve())

        # Cooldown and routing exhaustion formatters translate cleanly.
        cooldown_ts = int(datetime(2026, 5, 6, 14, 0).timestamp())
        check(
            "冷却中" in messages.format_cooldown(cooldown_ts, lang="zh-CN")
            and "cooling down" in messages.format_cooldown(cooldown_ts, lang="en-US")
            and "восстанавливается"
            in messages.format_cooldown(cooldown_ts, lang="ru-RU")
            and "クールダウン中" in messages.format_cooldown(cooldown_ts, lang="ja-JP"),
            "format_cooldown renders all supported languages",
        )
        check(
            messages.format_routing_exhausted("unavailable", [], lang="en-US")
            == "No configured OpenAI account is currently available."
            and "自动回退超时"
            in messages.format_routing_exhausted(
                "startup_timeout", [("local", "cooling")], lang="zh-CN"
            )
            and "attempt limit reached"
            in messages.format_routing_exhausted(
                "attempt_limit", [("a", "attempt_limit")], lang="en-US"
            )
            and "クールダウン中"
            in messages.format_routing_exhausted(
                "unavailable", [("a", "cooling")], lang="ja-JP"
            )
            and "отключён"
            in messages.format_routing_exhausted(
                "unavailable", [("a", "disabled")], lang="ru-RU"
            ),
            "format_routing_exhausted formats reasons and details per language",
        )
    finally:
        messages.set_language("zh-CN")


def test_usage_schemas() -> None:
    print("\n=== Usage protocol ===")
    current = {
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 35,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 1200,
                "reset_at": 1234567890,
            },
            "secondary_window": {
                "used_percent": 12,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 95000,
                "reset_at": 1234567890,
            },
        }
    }
    legacy = {
        "rate_limits": {
            "codex": [
                {
                    "usage_in_seconds": 6300,
                    "limit_in_seconds": 18000,
                    "resets_in_seconds": 1200,
                }
            ]
        }
    }
    parsed_current = oauth._parse_usage_payload(current)
    parsed_legacy = oauth._parse_usage_payload(legacy)
    check(len(parsed_current["windows"]) == 2, "current usage schema has both windows")
    check(
        parsed_current["windows"][0]["used_percent"] == 35.0,
        "current usage preserves percentage",
    )
    check(len(parsed_legacy["windows"]) == 1, "legacy usage schema remains supported")
    check(
        parsed_legacy["windows"][0]["used_percent"] == 35.0,
        "legacy usage is converted to percentage",
    )
    weekly = oauth._parse_usage_payload(
        {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {"used_percent": 4, "limit_window_seconds": 604800},
                "secondary_window": None,
            },
        }
    )
    check(weekly["plan_type"] == "pro", "usage exposes a known subscription plan")
    check(
        len(weekly["windows"]) == 1 and weekly["windows"][0]["label_seconds"] == 604800,
        "a Pro primary window remains weekly without an invented five-hour window",
    )
    for invalid in (None, True, "4", float("nan"), float("inf")):
        parsed = oauth._parse_usage_payload(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": invalid,
                        "limit_window_seconds": 604800,
                    }
                }
            }
        )
        check(
            parsed["windows"][0]["used_percent"] is None,
            "invalid usage remains unknown rather than zero used",
        )
        check(
            "100%" not in usage_service.format_usage(parsed),
            "unknown usage never advertises a full allowance",
        )

    # Passive header and codex.rate_limits event parsers.
    hdr_windows = oauth.parse_rate_limit_headers(
        {
            "X-Codex-Primary-Used-Percent": "12.5",
            "X-Codex-Primary-Window-Minutes": "300",
            "X-Codex-Primary-Reset-At": "1900000100",
            "X-Codex-Secondary-Used-Percent": "40",
            "X-Codex-Secondary-Window-Minutes": "10080",
            "X-Codex-Secondary-Reset-After-Seconds": "3600",
        },
        now=1000.0,
    )
    check(
        len(hdr_windows) == 2
        and hdr_windows[0]["label_seconds"] == 18000
        and hdr_windows[0]["used_percent"] == 12.5
        and hdr_windows[0]["reset_at"] == 1900000100
        and hdr_windows[1]["label_seconds"] == 604800
        and hdr_windows[1]["reset_at"] == 4600,
        "parse_rate_limit_headers parses primary and secondary windows",
    )
    check(
        oauth.parse_rate_limit_headers(
            {
                "x-codex-active-limit": "imagegen_premium",
                "x-codex-primary-used-percent": "100",
                "x-codex-primary-window-minutes": "1440",
            }
        )
        == [],
        "parse_rate_limit_headers ignores specialized image limits",
    )
    check(
        oauth.parse_rate_limit_headers(
            {
                "x-codex-primary-used-percent": "nan",
                "x-codex-primary-window-minutes": "300",
                "x-codex-secondary-used-percent": "20",
                "x-codex-secondary-window-minutes": "0",
            }
        )
        == [],
        "parse_rate_limit_headers skips non-finite and invalid windows",
    )

    ev_windows = oauth.parse_rate_limit_event(
        {
            "type": "codex.rate_limits",
            "metered_limit_name": "codex",
            "rate_limits": {
                "primary": {
                    "used_percent": 65,
                    "window_minutes": 300,
                    "reset_after_seconds": 600,
                },
                "secondary": None,
            },
        },
        now=2000.0,
    )
    check(
        len(ev_windows) == 1
        and ev_windows[0]["label_seconds"] == 18000
        and ev_windows[0]["used_percent"] == 65.0
        and ev_windows[0]["reset_at"] == 2600,
        "parse_rate_limit_event extracts partial codex windows",
    )
    check(
        oauth.parse_rate_limit_event(
            {
                "type": "codex.rate_limits",
                "metered_limit_name": "codex_bengalfox",
                "rate_limits": {"primary": {"used_percent": 90, "window_minutes": 300}},
            }
        )
        == [],
        "parse_rate_limit_event ignores non-account metered_limit_name",
    )

    # fetch_rate_limits forwards originator alongside User-Agent and version.
    usage_calls = []

    class _UsageClient:
        def __init__(self) -> None:
            self.closed = False

        async def get(self, url, **kwargs):
            usage_calls.append((url, kwargs))
            return _Response(200, current)

        async def aclose(self) -> None:
            self.closed = True

    usage_client = _UsageClient()

    async def run_usage_fetch() -> None:
        with patch.object(oauth, "create_proxy_client", return_value=usage_client):
            await oauth.fetch_rate_limits(
                "tok",
                "acc-1",
                None,
                "agent-test",
                "originator-test",
            )

    asyncio.run(run_usage_fetch())
    check(
        usage_calls[0][1]["headers"]["originator"] == "originator-test"
        and usage_calls[0][1]["headers"]["User-Agent"] == "agent-test"
        and usage_client.closed,
        "fetch_rate_limits sends originator and User-Agent",
    )


def test_error_classification() -> None:
    print("\n=== Upstream error classification ===")

    class _Error(RuntimeError):
        def __init__(self, status_code: int, body=None) -> None:
            super().__init__(f"HTTP {status_code}")
            self.status_code = status_code
            self.body = body

    check(
        oauth.classify_codex_error(_Error(401)) == "credential",
        "401 requires credential recovery",
    )
    check(
        oauth.classify_codex_error(
            _Error(429, {"error": {"code": "usage_limit_reached"}})
        )
        == "usage_limit",
        "subscription quota 429 is distinguished from ordinary rate limiting",
    )
    check(
        oauth.classify_codex_error(
            _Error(429, {"error": {"type": "usage_limit_reached"}})
        )
        == "usage_limit",
        "subscription quota is recognized when only the error type is set",
    )
    check(
        oauth.classify_codex_error(_Error(429)) == "rate_limit",
        "ordinary 429 remains ordinary rate limiting",
    )
    check(
        oauth.classify_codex_error(_Error(503)) == "temporary",
        "5xx is classified as temporary",
    )

    class _ParamError(_Error):
        def __init__(self, status_code: int, body=None, param: str = "") -> None:
            super().__init__(status_code, body)
            self.param = param

    check(
        oauth.is_service_tier_rejection(
            _ParamError(
                400,
                {"error": {"message": "Invalid parameter", "param": "service_tier"}},
                param="service_tier",
            ),
            "ultrafast",
        ),
        "400 with param=service_tier is detected as speed tier rejection",
    )
    check(
        oauth.is_service_tier_rejection(
            _Error(
                403,
                {
                    "detail": {
                        "code": "unsupported_service_tier",
                        "message": "Ultrafast is not available on this plan",
                    }
                },
            ),
            "ultrafast",
        ),
        "403 FastAPI detail rejecting service_tier is detected",
    )
    check(
        oauth.is_service_tier_rejection(
            _Error(422, {"detail": "priority tier is not supported for this model"}),
            "priority",
        ),
        "422 mentioning requested tier with rejection cue is detected",
    )
    check(
        not oauth.is_service_tier_rejection(
            _ParamError(
                400, {"error": {"param": "service_tier"}}, param="service_tier"
            ),
            "standard",
        ),
        "standard tier never triggers speed tier rejection",
    )
    check(
        not oauth.is_service_tier_rejection(
            _Error(
                429,
                {
                    "error": {
                        "code": "usage_limit_reached",
                        "message": "priority quota exceeded",
                    }
                },
            ),
            "priority",
        ),
        "usage_limit 429 is never misclassified as tier rejection",
    )
    check(
        not oauth.is_service_tier_rejection(
            _Error(401, {"error": {"message": "service_tier token expired"}}),
            "ultrafast",
        ),
        "401 credential failure is never misclassified as tier rejection",
    )
    check(
        not oauth.is_service_tier_rejection(
            _Error(503, {"error": {"message": "service_tier overloaded"}}),
            "ultrafast",
        ),
        "5xx temporary failure is never misclassified as tier rejection",
    )

    for lang, expected_phrase in (
        ("zh-CN", "响应速度"),
        ("en-US", "response speed"),
        ("ru-RU", "скорость ответа"),
        ("ja-JP", "応答速度"),
    ):
        formatted = messages.format_service_tier_unsupported(
            "Work", "gpt-5.4", "ultrafast", lang=lang
        )
        check(
            "Work" in formatted
            and "gpt-5.4" in formatted
            and "Ultrafast" in formatted
            and expected_phrase in formatted,
            f"format_service_tier_unsupported renders {lang}",
        )


if __name__ == "__main__":
    test_models()
    test_client_identity()
    asyncio.run(test_published_version())
    test_model_reasoning_levels()
    test_chat_languages()
    test_usage_schemas()
    test_error_classification()
    print()
    if FAILED:
        print(f"=== Protocol compatibility failed: {len(FAILED)} assertion(s) ===")
        for failure in FAILED:
            print(f"  - {failure}")
        raise SystemExit(1)
    print("=== Protocol compatibility passed ===")
