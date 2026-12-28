"""No-network device-login, account API, and Plugin Page regressions."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.abspath(
    os.environ.get("ASTRBOT_ROOT")
    or os.path.join(os.path.dirname(__file__), "..", "..", "AstrBot")
)
sys.path.insert(0, REPO_ROOT)
os.chdir(REPO_ROOT)

plugin = importlib.import_module("data.plugins.astrbot_plugin_openai_oauth.main")
effort = importlib.import_module(f"{plugin.__package__}.src.effort")
login = importlib.import_module(f"{plugin.__package__}.src.login")
oauth = importlib.import_module(f"{plugin.__package__}.src.oauth")
runtime = importlib.import_module(f"{plugin.__package__}.src.runtime")
web_api = importlib.import_module(f"{plugin.__package__}.src.web_api")
from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.register.star_handler import star_handlers_registry

FAILED: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILED.append(message)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    async def post(self, url: str, **kwargs) -> _FakeResponse:
        self.calls.append((url, kwargs))
        if not self._responses:
            raise AssertionError("response queue exhausted")
        return self._responses.pop(0)

    async def get(self, url: str, **kwargs) -> _FakeResponse:
        self.calls.append((url, kwargs))
        if not self._responses:
            raise AssertionError("response queue exhausted")
        return self._responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True


class _FakeRequest:
    def __init__(self, body: dict | None = None) -> None:
        self._body = body or {}
        self.method = "POST"
        self.url = SimpleNamespace(path="/extension", scheme="https")
        self.headers = {"host": "astrbot.example"}
        self.cookies = {}
        self.client = SimpleNamespace(host="198.51.100.8")
        self.query_params = SimpleNamespace(multi_items=list)

    async def json(self) -> dict:
        return self._body


def request_context(body: dict | None = None, *, username: str = "astrbot"):
    return bind_request_context(PluginRequest(_FakeRequest(body), username=username))


class _FakeConfig(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.saved = 0

    async def save_config_async(self) -> bool:
        self.saved += 1
        return True


class _FakeConfigManager:
    def __init__(self, conf: _FakeConfig) -> None:
        self.default_conf = conf


def source(*, key: str = "", proxy: str = "") -> dict:
    return {
        "id": runtime.PROVIDER_TYPE,
        "type": runtime.PROVIDER_TYPE,
        "provider": "openai",
        "provider_type": "chat_completion",
        "key": key,
        "proxy": proxy,
        "originator": oauth.DEFAULT_ORIGINATOR,
        "user_agent": oauth.default_user_agent(),
        "enable": True,
    }


def set_config(sources: list[dict]) -> _FakeConfig:
    conf = _FakeConfig({"provider_sources": sources})
    runtime._config_mgr = _FakeConfigManager(conf)
    return conf


def payload(response) -> dict:
    return json.loads(response.body)


def sent_text(event) -> str:
    parts: list[str] = []
    for message in event.sent:
        for item in getattr(message, "chain", None) or []:
            parts.append(getattr(item, "text", str(item)))
    return "\n".join(parts)


def jwt(payload_data: dict) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = encode(json.dumps({"alg": "RS256"}).encode())
    return f"{header}.{encode(json.dumps(payload_data).encode())}.sig"


def test_oauth_protocol_helpers() -> None:
    print("=== OAuth protocol helpers ===")
    client = _FakeClient(
        [
            _FakeResponse(
                200, {"device_auth_id": "d1", "user_code": "ABCD-1234", "interval": 5}
            )
        ]
    )
    with mock.patch.object(oauth, "create_proxy_client", return_value=client):
        result = asyncio.run(oauth.request_device_user_code())
    check(result == ("d1", "ABCD-1234", 5), "device user code is parsed")
    check(client.closed, "device-code client is closed")

    poll_client = _FakeClient(
        [
            _FakeResponse(403),
            _FakeResponse(200, {"authorization_code": "ac", "code_verifier": "cv"}),
        ]
    )
    with mock.patch.object(oauth, "create_proxy_client", return_value=poll_client):
        result = asyncio.run(oauth.poll_device_authorization("d", "u", 0.01))
    check(result == ("ac", "cv"), "polling waits for authorization")

    exchange_client = _FakeClient(
        [
            _FakeResponse(
                200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
            )
        ]
    )
    with mock.patch.object(oauth, "create_proxy_client", return_value=exchange_client):
        tokens = asyncio.run(oauth.exchange_authorization_code("ac", "cv"))
    check(
        tokens["access_token"] == "at",
        "authorization code exchange returns token payload",
    )
    check(
        exchange_client.calls[0][1]["data"]["code_verifier"] == "cv",
        "PKCE verifier is sent",
    )

    token = jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "user-abc"}})
    creds = oauth.build_credentials(token, "refresh", 3600)
    check(creds["schema_version"] == 1, "new logins create schema-v1 credentials")
    check(creds["account_id"] == "user-abc", "nested JWT account ID is extracted")


def test_server_owned_web_login_and_source_proxy() -> None:
    print("\n=== Server-owned web login and source proxy ===")
    login.discard_all_sessions()
    conf = set_config([source(key="old", proxy="http://source-proxy:8080")])
    observed_proxy: list[str | None] = []

    async def request_code(proxy: str | None):
        observed_proxy.append(proxy)
        return "device", "CODE-1234", 1

    async def run():
        with (
            mock.patch.object(oauth, "request_device_user_code", new=request_code),
            mock.patch.object(
                oauth,
                "poll_device_authorization",
                new=mock.AsyncMock(return_value=("authorization", "verifier")),
            ),
            mock.patch.object(
                oauth,
                "exchange_authorization_code",
                new=mock.AsyncMock(
                    return_value={
                        "access_token": "test-jwt-server.server.server",
                        "refresh_token": "rt-server",
                        "expires_in": 3600,
                    }
                ),
            ),
        ):
            with request_context(
                {
                    "source_id": runtime.PROVIDER_TYPE,
                    "proxy": "http://browser-controlled:8080",
                }
            ):
                started = await web_api._handle_device_start()
            start = payload(started)
            for _ in range(20):
                await asyncio.sleep(0)
                session = login._login_sessions.get(start["session_id"])
                if session and session.status not in {"pending", "saving"}:
                    break
            with request_context({"session_id": start["session_id"]}):
                completed = await web_api._handle_device_poll()
            return started, completed

    started, completed = asyncio.run(run())
    start = payload(started)
    done = payload(completed)
    stored = json.loads(conf["provider_sources"][0]["key"])
    check(start["status"] == "pending", "device start returns a pending session")
    check(start["user_code"] == "CODE-1234", "device code is returned to its owner")
    check(
        done
        == {"status": "success", "error": None, "source_id": runtime.PROVIDER_TYPE},
        "completed poll returns no credential",
    )
    check(
        observed_proxy == ["http://source-proxy:8080"], "browser proxy input is ignored"
    )
    check(stored["schema_version"] == 1, "login persists canonical credentials")
    check(
        stored["access_token"].endswith("server.server.server"),
        "server stores access token",
    )
    check(conf.saved == 1, "login saves configuration once")


def test_login_error_and_cancel() -> None:
    print("\n=== Login errors and cancellation ===")
    login.discard_all_sessions()
    set_config([source()])

    async def failed_start():
        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(side_effect=oauth.DeviceAuthError("not enabled")),
            ),
            request_context(),
        ):
            return await web_api._handle_device_start()

    response = asyncio.run(failed_start())
    check(response.status_code == 400, "device-code setup errors are reported safely")

    async def wait_forever(*_args):
        await asyncio.Event().wait()

    async def run_cancel():
        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(return_value=("device", "CODE", 5)),
            ),
            mock.patch.object(login, "_run_device_login", side_effect=wait_forever),
        ):
            with request_context(username="owner-a"):
                started = await web_api._handle_device_start()
            session_id = payload(started)["session_id"]
            with request_context({"session_id": session_id}, username="owner-b"):
                stolen = await web_api._handle_device_cancel()
            check(
                login._login_sessions[session_id].status == "pending",
                "another WebUI user leaves the owner's session unchanged",
            )
            with request_context({"session_id": session_id}, username="owner-a"):
                cancelled = await web_api._handle_device_cancel()
            await asyncio.sleep(0)
            return stolen, cancelled, session_id

    stolen, cancelled, session_id = asyncio.run(run_cancel())
    check(
        stolen.status_code == 200 and payload(stolen) == {"status": "expired"},
        "another WebUI user receives no session information",
    )
    check(
        payload(cancelled) == {"status": "cancelled"},
        "owner can cancel a login session",
    )
    check(
        session_id not in login._login_sessions, "cancelling removes the login session"
    )


def test_account_status_and_usage_api() -> None:
    print("\n=== Account status and quota APIs ===")
    token = "test-jwt-account.account.account"
    conf = set_config(
        [
            source(
                key=json.dumps(
                    {
                        "access_token": token,
                        "refresh_token": "rt-account",
                        "expires": 9999999999,
                        "account_id": "user-private",
                    }
                )
            )
        ]
    )

    async def usage(*_args):
        return {
            "allowed": True,
            "limit_reached": False,
            "windows": [
                {
                    "label_seconds": 18000,
                    "used_percent": 35.0,
                    "reset_after_seconds": 1200,
                    "reset_at": None,
                }
            ],
        }

    async def run():
        with request_context():
            status = await web_api._handle_account_status()
        with (
            mock.patch.object(oauth, "fetch_rate_limits", new=usage),
            request_context(),
        ):
            quota = await web_api._handle_account_usage()
        return status, quota

    status, quota = asyncio.run(run())
    status_data = payload(status)
    quota_data = payload(quota)
    serialized = json.dumps({"status": status_data, "quota": quota_data})
    check(status_data["status"] == "ready", "status API exposes ready state")
    check(quota_data["status"] == "success", "usage API returns normalized quota")
    check(
        quota_data["usage"]["windows"][0]["used_percent"] == 35.0, "usage is normalized"
    )
    check(
        token not in serialized and "user-private" not in serialized,
        "account APIs do not expose credentials",
    )
    check(
        status.headers["cache-control"] == "no-store", "account status is never cached"
    )
    check(conf.saved == 0, "normal quota query does not rewrite credentials")


def test_private_command_fallback() -> None:
    print("\n=== Private administrator command fallback ===")
    set_config([source()])
    handler = next(
        item
        for item in star_handlers_registry
        if item.handler_name == "openai_login"
        and item.handler_module_path == plugin.__name__
    )
    check(
        any(
            isinstance(filter_, PermissionTypeFilter)
            and filter_.permission_type == PermissionType.ADMIN
            for filter_ in handler.event_filters
        ),
        "command keeps the AstrBot ADMIN filter",
    )

    class _Event:
        def __init__(self, private: bool = True) -> None:
            self.private = private
            self.unified_msg_origin = "test:FriendMessage:admin-1"
            self.call_llm = True
            self.sent: list = []

        def should_call_llm(self, value: bool) -> None:
            self.call_llm = value

        def is_private_chat(self) -> bool:
            return self.private

        async def send(self, message) -> None:
            self.sent.append(message)

    async def run():
        event = _Event()
        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(return_value=("device", "CODE", 0)),
            ),
            mock.patch.object(
                oauth,
                "poll_device_authorization",
                new=mock.AsyncMock(return_value=("authorization", "verifier")),
            ),
            mock.patch.object(
                oauth,
                "exchange_authorization_code",
                new=mock.AsyncMock(
                    return_value={
                        "access_token": "test-jwt-command.command.command",
                        "refresh_token": "rt-command",
                        "expires_in": 3600,
                    }
                ),
            ),
        ):
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event)
            for _ in range(10):
                await asyncio.sleep(0)
        return event

    event = asyncio.run(run())
    sent = sent_text(event)
    check(event.call_llm is False, "command suppresses the default LLM")
    check("CODE" in sent, "command sends a one-time device code")
    check(
        "rt-command" not in sent and "command.command.command" not in sent,
        "command never sends tokens",
    )
    login._cancel_all_command_login_tasks()


def test_command_login_names_account_and_cancels() -> None:
    print("\n=== Command login naming and cancellation ===")
    conf = set_config([source()])

    class _Event:
        unified_msg_origin = "test:FriendMessage:admin-2"

        def __init__(self) -> None:
            self.sent: list = []

        def should_call_llm(self, value: bool) -> None:
            pass

        def is_private_chat(self) -> bool:
            return True

        async def send(self, message) -> None:
            self.sent.append(message)

    access = jwt(
        {
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-mail"},
            "https://api.openai.com/profile": {"email": "person@example.com"},
        }
    )

    async def named_login():
        event = _Event()
        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(return_value=("device", "CODE", 0)),
            ),
            mock.patch.object(
                oauth,
                "poll_device_authorization",
                new=mock.AsyncMock(return_value=("authorization", "verifier")),
            ),
            mock.patch.object(
                oauth,
                "exchange_authorization_code",
                new=mock.AsyncMock(
                    return_value={
                        "access_token": access,
                        "refresh_token": "rt-mail",
                        "expires_in": 3600,
                    }
                ),
            ),
        ):
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event)
            task = login._command_login_tasks.get(event.unified_msg_origin)
            if task is not None:
                await task
        return event

    event = asyncio.run(named_login())
    added = [s for s in conf["provider_sources"] if s.get("credential_mode")]
    check(
        [s.get("name") for s in added] == ["person@example.com"],
        "a command login is named after the account email",
    )
    check("person@example.com" in sent_text(event), "the reply names the account")

    async def cancelled_login():
        event = _Event()
        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(return_value=("device", "CODE", 0)),
            ),
            mock.patch.object(
                oauth,
                "poll_device_authorization",
                new=mock.AsyncMock(side_effect=lambda *_: asyncio.Event().wait()),
            ),
        ):
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event)
            task = login._command_login_tasks[event.unified_msg_origin]
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event, "cancel")
            await asyncio.gather(task, return_exceptions=True)
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event, "cancel")
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event, "other")
        return event, task

    event, task = asyncio.run(cancelled_login())
    text = sent_text(event)
    check(task.cancelled(), "/openai_login cancel stops the waiting login")
    check("已取消" in text, "cancellation is confirmed")
    check("没有进行中" in text, "a second cancel says nothing is in progress")
    check("用法" in text, "an unknown action shows the usage")
    check(
        event.unified_msg_origin not in login._command_login_tasks,
        "the cancelled login leaves no task behind",
    )


def test_effort_command() -> None:
    print("\n=== Session reasoning-effort command ===")
    handler = next(
        item
        for item in star_handlers_registry
        if item.handler_name == "effort" and item.handler_module_path == plugin.__name__
    )
    check(
        any(
            isinstance(filter_, PermissionTypeFilter)
            and filter_.permission_type == PermissionType.ADMIN
            for filter_ in handler.event_filters
        ),
        "/effort keeps the AstrBot ADMIN filter",
    )

    class _Provider:
        def __init__(self, provider_type: str) -> None:
            self.provider_type = provider_type
            self.provider_config = {"custom_extra_body": {"reasoning_effort": "medium"}}

        def meta(self):
            return SimpleNamespace(type=self.provider_type)

    class _Context:
        def __init__(self, provider, selected_provider=None) -> None:
            self.provider = provider
            self.selected_provider = selected_provider
            self.umos: list[str] = []
            self.selected_provider_ids: list[str] = []

        async def get_using_provider_async(self, umo: str):
            self.umos.append(umo)
            return self.provider

        def get_provider_by_id(self, provider_id: str):
            self.selected_provider_ids.append(provider_id)
            return self.selected_provider

    class _Event:
        def __init__(self) -> None:
            self.unified_msg_origin = "test:FriendMessage:effort-session"
            self.call_llm = True
            self.sent: list = []
            self.extras: dict[str, object] = {}

        def get_extra(self, key: str):
            return self.extras.get(key)

        def should_call_llm(self, value: bool) -> None:
            self.call_llm = value

        async def send(self, message) -> None:
            self.sent.append(message)

    provider = _Provider(runtime.PROVIDER_TYPE)
    context = _Context(provider)
    plugin_instance = SimpleNamespace(context=context)
    event = _Event()
    fake_sp = SimpleNamespace(
        get_async=mock.AsyncMock(return_value="high"),
        put_async=mock.AsyncMock(),
        remove_async=mock.AsyncMock(),
    )

    async def run() -> None:
        with mock.patch.object(effort, "sp", fake_sp):
            await plugin.OpenAI_OAuth_Plugin.effort(plugin_instance, event, "max")
            await plugin.OpenAI_OAuth_Plugin.effort(plugin_instance, event)
            await plugin.OpenAI_OAuth_Plugin.effort(
                plugin_instance,
                event,
                "default",
            )
            await plugin.OpenAI_OAuth_Plugin.effort(
                plugin_instance,
                event,
                "unsupported",
            )

    asyncio.run(run())
    check(event.call_llm is False, "/effort suppresses the default LLM")
    check(
        context.umos == [event.unified_msg_origin] * 4,
        "/effort resolves the active provider for the current UMO",
    )
    fake_sp.put_async.assert_awaited_once_with(
        "umo",
        event.unified_msg_origin,
        effort._SESSION_EFFORT_KEY,
        "max",
    )
    fake_sp.remove_async.assert_awaited_once_with(
        "umo",
        event.unified_msg_origin,
        effort._SESSION_EFFORT_KEY,
    )
    text = sent_text(event)
    check("high" in text, "/effort shows the current session override")
    check("不支持" in text, "/effort rejects unsupported values")

    limited_provider = _Provider(runtime.PROVIDER_TYPE)
    limited_provider.provider_config["model"] = "gpt-limited"
    limited_event = _Event()
    persistent_event = _Event()
    limited_sp = SimpleNamespace(
        get_async=mock.AsyncMock(return_value=None),
        put_async=mock.AsyncMock(),
        remove_async=mock.AsyncMock(),
    )
    oauth.remember_catalog(
        {
            "models": [
                {
                    "slug": "gpt-limited",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "high"},
                        {"effort": "persistent"},
                    ],
                }
            ]
        }
    )

    async def run_limited() -> None:
        with mock.patch.object(effort, "sp", limited_sp):
            limited = SimpleNamespace(context=_Context(limited_provider))
            await plugin.OpenAI_OAuth_Plugin.effort(limited, limited_event, "max")
            await plugin.OpenAI_OAuth_Plugin.effort(limited, limited_event)
            await plugin.OpenAI_OAuth_Plugin.effort(limited, limited_event, "ultra")
            await plugin.OpenAI_OAuth_Plugin.effort(
                limited, persistent_event, "persistent"
            )

    try:
        asyncio.run(run_limited())
    finally:
        oauth._catalog_efforts.clear()
    limited_text = sent_text(limited_event)
    check(
        limited_sp.put_async.await_count == 0,
        "/effort rejects a level the current model does not list",
    )
    check(
        "可用值：low, high" in limited_text and "persistent" not in limited_text,
        "/effort help and errors only list selectable model levels",
    )
    check(
        "不支持" in sent_text(persistent_event),
        "/effort rejects persistent even when the model catalog lists it",
    )

    selected_event = _Event()
    selected_event.extras["selected_provider"] = "OpenAI Subscribe/gpt-5.6-luna"
    selected_context = _Context(
        _Provider("openai"),
        _Provider(runtime.PROVIDER_TYPE),
    )
    selected_instance = SimpleNamespace(context=selected_context)
    selected_sp = SimpleNamespace(
        get_async=mock.AsyncMock(),
        put_async=mock.AsyncMock(),
        remove_async=mock.AsyncMock(),
    )

    async def run_selected_provider() -> None:
        with mock.patch.object(effort, "sp", selected_sp):
            await plugin.OpenAI_OAuth_Plugin.effort(
                selected_instance,
                selected_event,
                "high",
            )

    asyncio.run(run_selected_provider())
    check(
        selected_context.selected_provider_ids == ["OpenAI Subscribe/gpt-5.6-luna"],
        "/effort honors the WebChat selected provider",
    )
    check(
        selected_context.umos == [],
        "WebChat selected provider takes precedence over the UMO default",
    )
    selected_sp.put_async.assert_awaited_once_with(
        "umo",
        selected_event.unified_msg_origin,
        effort._SESSION_EFFORT_KEY,
        "high",
    )

    other_event = _Event()
    other_context = _Context(_Provider("openai"))
    other_instance = SimpleNamespace(context=other_context)
    other_sp = SimpleNamespace(
        get_async=mock.AsyncMock(),
        put_async=mock.AsyncMock(),
        remove_async=mock.AsyncMock(),
    )

    async def run_other_provider() -> None:
        with mock.patch.object(effort, "sp", other_sp):
            await plugin.OpenAI_OAuth_Plugin.effort(
                other_instance,
                other_event,
                "high",
            )

    asyncio.run(run_other_provider())
    other_sp.put_async.assert_not_awaited()
    check(
        "未使用 OpenAI Subscribe" in sent_text(other_event),
        "/effort rejects non-OpenAI providers",
    )


def test_plugin_page_assets() -> None:
    print("\n=== Plugin Page bridge assets ===")
    from astrbot.dashboard.services import plugin_page_service as pages
    from astrbot.dashboard.services.chat_service import ChatService

    root = Path(__file__).resolve().parents[1]
    page_root = root / "views" / "providers"
    metadata = (root / "metadata.yaml").read_text(encoding="utf-8")
    service = object.__new__(pages.PluginPageService)
    service.plugin_manager = SimpleNamespace(plugin_store_path=root.parent)
    meta = SimpleNamespace(
        name="astrbot_plugin_openai_oauth",
        root_dir_name=root.name,
        reserved=False,
        activated=True,
        views=[],
    )

    if hasattr(ChatService, "get_chat_view"):
        import yaml
        from astrbot.core.message.interactive_ui import ViewSpec

        manifest = yaml.safe_load(metadata)
        meta.views = [ViewSpec(**v) for v in manifest["views"]]
    if hasattr(pages, "local_views_root"):
        from astrbot.core.star.runtime.in_process import discover_local_views
        from astrbot.core.star.star import PluginRuntimeKind

        meta.runtime_kind = PluginRuntimeKind.IN_PROCESS
        meta.views = discover_local_views(root, meta.views)
        check(
            any(
                v.name == "image_progress" and v.target == "chat_message"
                for v in meta.views
            ),
            "Runtime preserves the image progress card",
        )
    original = pages.PluginPageService.discover_plugin_pages
    with (
        mock.patch.object(plugin.chatui_citations, "install", side_effect=TypeError),
        runtime._install_dashboard_hooks(),
    ):
        entries = asyncio.run(service.serialize_plugin_pages(meta))
        check(
            [page["name"] for page in entries] == ["providers"],
            "Only Providers appears in the sidebar",
        )
        asset = asyncio.run(
            service.resolve_plugin_page_file(meta, "providers", "app.js")
        )
        check(
            asset.samefile(page_root / "app.js"),
            "Providers serves the bundled script",
        )
    check(
        pages.PluginPageService.discover_plugin_pages is original,
        "Page discovery restored on unload",
    )
    html = (page_root / "index.html").read_text(encoding="utf-8")
    app = (page_root / "app.js").read_text(encoding="utf-8")
    css = (page_root / "style.css").read_text(encoding="utf-8")
    translations = (page_root / "strings.js").read_text(encoding="utf-8")
    check(
        'import { strings } from "./strings.js";' in app,
        "Plugin Page imports its translations as a module",
    )
    app += translations

    check("./app.js" in html, "Plugin Page loads external JavaScript")
    check("/api/plugin/page/bridge-sdk.js" in html, "Plugin Page loads the bridge SDK")
    check("--astrbot-color-primary" in css, "Plugin Page reads host theme color tokens")
    check(
        "category: provider_adapter" in metadata,
        "Plugin metadata declares provider_adapter marketplace category",
    )
    check("await bridge.ready()" in app, "Plugin Page waits for bridge readiness")
    check('bridge.apiPost("device/start",' in app, "page starts through the bridge")
    check('bridge.apiPost("device/poll"' in app, "page polls through the bridge")
    check('bridge.apiPost("device/cancel"' in app, "page can cancel through the bridge")
    check('bridge.apiPost("providers/list"' in app, "page reads safe provider status")
    check('bridge.apiPost("account/usage"' in app, "page queries quota explicitly")
    check("fetch(" not in app, "page does not bypass the bridge")
    check(
        "localStorage" not in app and "document.cookie" not in app,
        "page does not read credentials",
    )
    check("Authorization" not in app, "page does not handle Dashboard tokens")
    check(
        "transport-warning" not in html and "location.protocol" not in app,
        "page does not render an HTTP warning",
    )


def test_entry_point_terminates_login_tasks() -> None:
    print("\n=== Entry-point unload cancels command and WebUI login ===")
    set_config([source()])

    async def run():
        event = SimpleNamespace(
            should_call_llm=lambda _value: None,
            is_private_chat=lambda: True,
            unified_msg_origin="private:unload-test",
            send=mock.AsyncMock(),
        )
        pending = asyncio.Event()

        async def wait_for_authorization(*_args, **_kwargs):
            await pending.wait()

        with (
            mock.patch.object(
                oauth,
                "request_device_user_code",
                new=mock.AsyncMock(return_value=("device", "CODE", 1)),
            ),
            mock.patch.object(
                oauth, "poll_device_authorization", new=wait_for_authorization
            ),
        ):
            with request_context():
                response = await web_api._handle_device_start()
            session = login._login_sessions[payload(response)["session_id"]]
            web_task = session.task
            expiry = session.expiry_handle
            await plugin.OpenAI_OAuth_Plugin.openai_login(None, event)
            command_task = login._command_login_tasks[event.unified_msg_origin]
            await asyncio.sleep(0)
            await plugin.OpenAI_OAuth_Plugin.terminate(
                SimpleNamespace(_version_task=None)
            )
            await asyncio.gather(web_task, command_task, return_exceptions=True)
            check(web_task.cancelled(), "unload cancels the pending WebUI login")
            check(command_task.cancelled(), "unload cancels the pending command login")
            check(expiry.cancelled(), "unload cancels the session expiry callback")
            check(
                not login._login_sessions and not login._command_login_tasks,
                "unload clears both login registries",
            )

    asyncio.run(run())


def main() -> int:
    old_manager = runtime._config_mgr
    try:
        test_oauth_protocol_helpers()
        test_server_owned_web_login_and_source_proxy()
        test_login_error_and_cancel()
        test_account_status_and_usage_api()
        test_private_command_fallback()
        test_command_login_names_account_and_cancels()
        test_effort_command()
        test_plugin_page_assets()
        test_entry_point_terminates_login_tasks()
    finally:
        login.discard_all_sessions()
        login._cancel_all_command_login_tasks()
        runtime._config_mgr = old_manager
    print()
    if FAILED:
        print(f"=== Login regressions failed: {len(FAILED)} assertion(s) ===")
        for failure in FAILED:
            print(f"  - {failure}")
        return 1
    print("=== Login regressions passed ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
