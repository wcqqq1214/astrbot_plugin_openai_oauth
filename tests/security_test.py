"""Focused regression tests for the plugin Web login security boundary.

Run with the AstrBot checkout interpreter so the real plugin request adapter is
available, as documented in AGENTS.md.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.abspath(
    os.environ.get("ASTRBOT_ROOT")
    or os.path.join(os.path.dirname(__file__), "..", "..", "AstrBot")
)
PLUGIN_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)
os.chdir(REPO_ROOT)

plugin = importlib.import_module("data.plugins.astrbot_plugin_openai_oauth.main")
login = importlib.import_module(f"{plugin.__package__}.src.login")
oauth = importlib.import_module(f"{plugin.__package__}.src.oauth")
runtime = importlib.import_module(f"{plugin.__package__}.src.runtime")
web_api = importlib.import_module(f"{plugin.__package__}.src.web_api")
credential_seal = importlib.import_module(f"{plugin.__package__}.src.credential_seal")
credential_store = importlib.import_module(f"{plugin.__package__}.src.credential_store")
from astrbot.api.web import PluginRequest, bind_request_context


class _FakeRequest:
    def __init__(
        self,
        body: dict | None = None,
        *,
        scheme: str = "https",
        client_host: str = "198.51.100.8",
        host: str = "astrbot.example",
        method: str = "POST",
    ) -> None:
        self._body = body or {}
        self.method = method
        self.url = SimpleNamespace(path="/extension", scheme=scheme, query="")
        self.headers = {"host": host}
        self.cookies = {}
        self.client = SimpleNamespace(host=client_host)
        self.query_params = SimpleNamespace(multi_items=list)

    async def json(self) -> dict:
        return self._body


def _plugin_request(
    body: dict | None = None,
    *,
    username: str = "astrbot",
    scheme: str = "https",
    client_host: str = "198.51.100.8",
    host: str = "astrbot.example",
    method: str = "POST",
) -> PluginRequest:
    return PluginRequest(
        _FakeRequest(
            body,
            scheme=scheme,
            client_host=client_host,
            host=host,
            method=method,
        ),
        username=username,
    )


def _payload(response) -> dict:
    return json.loads(response.body)


class _FakeConfig(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.saved = 0

    async def save_config_async(self) -> None:
        self.saved += 1


class _FakeConfigManager:
    def __init__(self) -> None:
        self.default_conf = _FakeConfig({"provider_sources": []})


class _FakeContext:
    def __init__(self) -> None:
        self.astrbot_config_mgr = object()
        self.routes = []

    def register_web_api(self, *route) -> None:
        self.routes.append(route)

    def get_registered_star(self, star_name: str) -> None:
        return None


class LoginBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        runtime._config_mgr = _FakeConfigManager()

    def tearDown(self) -> None:
        login.discard_all_sessions()
        runtime._config_mgr = None

    def test_authenticated_public_http_start_is_allowed(self) -> None:
        async def run():
            remote_request = _plugin_request(scheme="http")
            remote_request.headers["x-forwarded-proto"] = "https"
            with (
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 5)),
                ),
                mock.patch.object(login, "_run_device_login", new=mock.AsyncMock()),
                bind_request_context(remote_request),
            ):
                return await web_api._handle_device_start()

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)

    def test_missing_identity_is_rejected(self) -> None:
        async def run():
            with (
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 5)),
                ) as request_code,
                bind_request_context(_plugin_request(username=None)),
            ):
                response = await web_api._handle_device_start()
            return response, request_code

        response, request_code = asyncio.run(run())
        self.assertEqual(response.status_code, 403)
        request_code.assert_not_awaited()

    def test_api_key_cannot_enter_account_or_login_boundaries(self) -> None:
        async def run():
            with bind_request_context(_plugin_request(username="api_key:key-1")):
                start = await web_api._handle_device_start()
            with bind_request_context(_plugin_request(username="api_key:key-1")):
                status = await web_api._handle_account_status()
            with bind_request_context(_plugin_request(username="api_key:key-1")):
                usage = await web_api._handle_account_usage()
            with bind_request_context(_plugin_request(username="api_key:key-1")):
                listing = await web_api._handle_providers_list()
                update = await web_api._handle_provider_update()
                delete = await web_api._handle_provider_delete()
            return start, status, usage, listing, update, delete

        with mock.patch.object(
            oauth,
            "request_device_user_code",
            new=mock.AsyncMock(return_value=("device", "CODE", 5)),
        ) as request_code:
            responses = asyncio.run(run())
        self.assertTrue(all(response.status_code == 403 for response in responses))
        request_code.assert_not_awaited()

    def test_standalone_login_route_is_not_registered(self) -> None:
        context = _FakeContext()
        original_manager = runtime._config_mgr
        try:
            plugin.OpenAI_OAuth_Plugin(context, config={})
        finally:
            runtime._config_mgr = original_manager
        routes = [route[0] for route in context.routes]
        self.assertNotIn("/astrbot_plugin_openai_oauth/login", routes)
        self.assertEqual(
            routes,
            [
                "/astrbot_plugin_openai_oauth/providers/list",
                "/astrbot_plugin_openai_oauth/routing/update",
                "/astrbot_plugin_openai_oauth/settings/update",
                "/astrbot_plugin_openai_oauth/providers/update",
                "/astrbot_plugin_openai_oauth/providers/delete",
                "/astrbot_plugin_openai_oauth/device/start",
                "/astrbot_plugin_openai_oauth/device/poll",
                "/astrbot_plugin_openai_oauth/device/cancel",
                "/astrbot_plugin_openai_oauth/account/status",
                "/astrbot_plugin_openai_oauth/account/usage",
            ],
        )

    def test_login_sessions_are_bounded_and_bound_to_their_owner(self) -> None:
        async def wait_forever(*_args):
            await asyncio.Event().wait()

        async def run():
            with (
                mock.patch.object(web_api, "_MAX_LOGIN_SESSIONS", 1),
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 5)),
                ),
                mock.patch.object(login, "_run_device_login", side_effect=wait_forever),
            ):
                with bind_request_context(_plugin_request(username="owner-a")):
                    first = await web_api._handle_device_start()
                first_data = _payload(first)
                with bind_request_context(_plugin_request(username="owner-b")):
                    second = await web_api._handle_device_start()
                with bind_request_context(
                    _plugin_request(
                        {"session_id": first_data["session_id"]}, username="owner-b"
                    )
                ):
                    stolen_poll = await web_api._handle_device_poll()
                return first, second, stolen_poll

        first, second, stolen_poll = asyncio.run(run())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        # Errors are stable codes that the Plugin View translates.
        self.assertEqual(
            _payload(second), {"status": "error", "message": "login_sessions_full"}
        )
        self.assertEqual(stolen_poll.status_code, 200)
        self.assertEqual(_payload(stolen_poll), {"status": "expired"})

    def test_missing_and_expired_sessions_return_a_terminal_status(self) -> None:
        async def run():
            for handler in (web_api._handle_device_poll, web_api._handle_device_cancel):
                for session_id in ("missing", "expired"):
                    if session_id == "expired":
                        login._login_sessions[session_id] = login.DeviceLoginSession(
                            owner="owner-a",
                            status=login.LoginStatus.PENDING,
                            expires_at=0,
                        )
                    with bind_request_context(
                        _plugin_request({"session_id": session_id}, username="owner-a")
                    ):
                        response = await handler()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(_payload(response), {"status": "expired"})
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertNotIn(session_id, login._login_sessions)

        asyncio.run(run())

    def test_login_sessions_have_a_per_user_limit(self) -> None:
        async def wait_forever(*_args):
            await asyncio.Event().wait()

        async def start(username: str, name: str = "ChatGPT"):
            with bind_request_context(
                _plugin_request({"name": name}, username=username)
            ):
                return await web_api._handle_device_start()

        async def run():
            with (
                mock.patch.object(web_api, "_MAX_LOGIN_SESSIONS", 3),
                mock.patch.object(web_api, "_MAX_LOGIN_SESSIONS_PER_USER", 1),
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 5)),
                ),
                mock.patch.object(login, "_run_device_login", side_effect=wait_forever),
            ):
                first = await start("owner-a")
                same_owner = await start("owner-a")
                other_owner = await start("owner-b")
                over_limit = await start("owner-a", "Another provider")
                return first, same_owner, other_owner, over_limit

        first, same_owner, other_owner, over_limit = asyncio.run(run())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(same_owner.status_code, 200)
        self.assertEqual(
            _payload(first)["session_id"],
            _payload(same_owner)["session_id"],
        )
        self.assertEqual(other_owner.status_code, 200)
        self.assertEqual(over_limit.status_code, 429)

    def test_expiry_cancels_task_and_removes_session(self) -> None:
        async def run():
            started = asyncio.Event()

            async def pending():
                started.set()
                await asyncio.Event().wait()

            task = asyncio.create_task(pending())
            await started.wait()
            login._login_sessions["expiring"] = login.DeviceLoginSession(
                owner="owner-a",
                status=login.LoginStatus.PENDING,
                task=task,
            )
            login.schedule_session_expiry("expiring", 0)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return task

        task = asyncio.run(run())
        self.assertNotIn("expiring", login._login_sessions)
        self.assertTrue(task.cancelled())

    def test_success_is_server_persisted_without_returning_credentials(self) -> None:
        fake_manager = _FakeConfigManager()
        runtime._config_mgr = fake_manager
        key_dir = self.enterContext(tempfile.TemporaryDirectory(prefix="seal-"))
        sealer = credential_seal.FernetCredentialSealer(Path(key_dir, "credential.key"))
        self.enterContext(mock.patch.object(runtime, "_credential_sealer", sealer))

        async def run():
            with (
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 1)),
                ),
                mock.patch.object(
                    oauth,
                    "poll_device_authorization",
                    new=mock.AsyncMock(return_value=("auth-code", "verifier")),
                ),
                mock.patch.object(
                    oauth,
                    "exchange_authorization_code",
                    new=mock.AsyncMock(
                        return_value={
                            "access_token": "fake-access",
                            "refresh_token": "fake-refresh",
                            "expires_in": 3600,
                        }
                    ),
                ),
            ):
                with bind_request_context(_plugin_request(username="owner-a")):
                    start = await web_api._handle_device_start()
                session_id = _payload(start)["session_id"]
                for _ in range(20):
                    session = login._login_sessions.get(session_id)
                    if session and session.status not in {"pending", "saving"}:
                        break
                    await asyncio.sleep(0)
                with bind_request_context(
                    _plugin_request({"session_id": session_id}, username="owner-a")
                ):
                    first_poll = await web_api._handle_device_poll()
                with bind_request_context(
                    _plugin_request({"session_id": session_id}, username="owner-a")
                ):
                    replay = await web_api._handle_device_poll()
                return first_poll, replay

        first_poll, replay = asyncio.run(run())
        first_data = _payload(first_poll)
        self.assertEqual(first_data["status"], "success")
        self.assertIsNone(first_data["error"])
        self.assertEqual(set(first_data), {"status", "error", "source_id"})
        self.assertEqual(first_poll.headers["cache-control"], "no-store")
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(_payload(replay), {"status": "expired"})
        source = fake_manager.default_conf["provider_sources"][0]
        # The config holds only ciphertext; the key stays in plugin data.
        self.assertTrue(source["key"].startswith(credential_store.SEALED_PREFIX))
        self.assertNotIn("fake-access", source["key"])
        self.assertNotIn("fake-refresh", source["key"])
        self.assertEqual(
            credential_store.parse_credentials(source["key"], sealer)["access_token"],
            "fake-access",
        )
        self.assertEqual(os.stat(sealer.key_path).st_mode & 0o777, 0o600)
        self.assertEqual(fake_manager.default_conf.saved, 1)
        self.assertFalse(hasattr(web_api, "_handle_save_creds"))

    def test_exchange_failure_does_not_persist_partial_credentials(self) -> None:
        fake_manager = _FakeConfigManager()
        runtime._config_mgr = fake_manager

        async def run():
            with (
                mock.patch.object(
                    oauth,
                    "request_device_user_code",
                    new=mock.AsyncMock(return_value=("device", "CODE", 1)),
                ),
                mock.patch.object(
                    oauth,
                    "poll_device_authorization",
                    new=mock.AsyncMock(return_value=("auth-code", "verifier")),
                ),
                mock.patch.object(
                    oauth,
                    "exchange_authorization_code",
                    new=mock.AsyncMock(side_effect=RuntimeError("network failed")),
                ),
            ):
                with bind_request_context(_plugin_request(username="owner-a")):
                    start = await web_api._handle_device_start()
                session_id = _payload(start)["session_id"]
                for _ in range(20):
                    session = login._login_sessions.get(session_id)
                    if session and session.status not in {"pending", "saving"}:
                        break
                    await asyncio.sleep(0)
                with bind_request_context(
                    _plugin_request({"session_id": session_id}, username="owner-a")
                ):
                    return await web_api._handle_device_poll()

        response = asyncio.run(run())
        self.assertEqual(_payload(response)["status"], "error")
        self.assertEqual(fake_manager.default_conf["provider_sources"], [])
        self.assertEqual(fake_manager.default_conf.saved, 0)


class StaticSecurityTests(unittest.TestCase):
    def test_http_runtime_switch_is_removed_from_schema_and_module(self) -> None:
        schema_path = os.path.join(PLUGIN_ROOT, "_conf_schema.json")
        with open(schema_path, encoding="utf-8") as source:
            schema = json.load(source)
        self.assertNotIn("allow_insecure_local_http", schema)
        self.assertFalse(hasattr(web_api, "_allow_insecure_local_http"))
        root = Path(PLUGIN_ROOT)
        for path in [root / "main.py", *sorted((root / "src").glob("*.py"))]:
            with self.subTest(path=path.name):
                self.assertNotIn(
                    "allow_insecure_local_http", path.read_text(encoding="utf-8")
                )

    def test_release_actions_are_pinned_to_full_commit_shas(self) -> None:
        workflow = os.path.join(PLUGIN_ROOT, ".github", "workflows", "release.yml")
        with open(workflow, encoding="utf-8") as source:
            content = source.read()
        uses = re.findall(r"^\s*uses:\s*([^\s#]+)", content, flags=re.MULTILINE)
        self.assertGreaterEqual(len(uses), 3)
        for action in uses:
            self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
