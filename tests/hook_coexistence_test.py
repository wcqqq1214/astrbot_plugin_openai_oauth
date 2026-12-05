"""Regressions for a second plugin wrapping the same dashboard hooks."""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from copy import deepcopy
from functools import wraps
from inspect import iscoroutinefunction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent))
import provider_registry_test as fixtures
from astrbot.dashboard.services.config_service import ProviderConfigService

model_editor = importlib.import_module(
    f"{fixtures.plugin.__package__}.src.model_editor"
)
source_editor = importlib.import_module(
    f"{fixtures.plugin.__package__}.src.source_editor"
)

OTHER_SOURCE = "Other Subscribe"
OTHER_TYPE = "Other Subscribe"
HOOKS = (
    "upsert_provider_source",
    "get_provider_schema",
    "create_provider",
    "update_provider",
)


class CoexistingPlugin:
    """A second plugin that wraps the same service hooks and keeps its own hook."""

    def __init__(self, *, inherits_markers=False):
        self.calls = []
        self.inherits_markers = inherits_markers

    def install(self):
        installed = []
        for name in HOOKS:
            original = getattr(ProviderConfigService, name)
            updated = ("__dict__",) if self.inherits_markers else ()
            if iscoroutinefunction(original):

                @wraps(original, updated=updated)
                async def wrapper(*args, original=original, name=name, **kwargs):
                    self.calls.append(name)
                    return await original(*args, **kwargs)

            else:

                @wraps(original, updated=updated)
                def wrapper(*args, original=original, name=name, **kwargs):
                    self.calls.append(name)
                    return original(*args, **kwargs)

            setattr(ProviderConfigService, name, wrapper)
            installed.append((name, wrapper, original))

        def remove():
            for name, wrapper, original in installed:
                if getattr(ProviderConfigService, name) is wrapper:
                    setattr(ProviderConfigService, name, original)

        return remove


class HookCoexistenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.RegistryTests.setUp(self)
        self.conf["provider"] = [
            {"id": "existing-model", "provider_source_id": "OpenAI Subscribe"},
            {"id": "other-model", "provider_source_id": OTHER_SOURCE},
        ]
        self.manager = SimpleNamespace(
            provider_sources_config=None,
            reload=AsyncMock(),
            create_provider=AsyncMock(),
            update_provider=AsyncMock(),
        )
        self.service = ProviderConfigService(
            SimpleNamespace(astrbot_config=self.conf, provider_manager=self.manager)
        )
        self.other = CoexistingPlugin()
        save = patch("astrbot.dashboard.services.config_service.save_config")
        save.start()
        self.addCleanup(save.stop)
        self.addCleanup(self.restore_host_hooks)

    def restore_host_hooks(self):
        for name in HOOKS:
            current = getattr(ProviderConfigService, name)
            while wrapped := getattr(current, "__wrapped__", None):
                current = wrapped
            setattr(ProviderConfigService, name, current)

    async def prepare(self):
        """Migrate the subscription accounts and add an unrelated source."""
        await self.registry.migrate()
        self.conf["provider_sources"].append(
            {"id": OTHER_SOURCE, "type": OTHER_TYPE, "key": "", "enable": True}
        )

    def install_openai(self):
        remove = source_editor.install(self.coordinator)
        self.addCleanup(remove)
        return remove

    def install_other(self):
        remove = self.other.install()
        self.addCleanup(remove)
        return remove

    async def save_openai_source(self, **changes):
        stale = {**deepcopy(self.registry.gateway()), **changes}
        async with asyncio.timeout(2):
            await self.service.upsert_provider_source("OpenAI Subscribe", stale)
        return stale

    async def save_other_source(self, **changes):
        source = {**deepcopy(self.conf["provider_sources"][-1]), **changes}
        await self.service.upsert_provider_source(OTHER_SOURCE, source)
        return source

    def openai_schema_field(self):
        items = self.service.get_provider_schema()["config_schema"]["provider"]["items"]
        return items.get(model_editor.FIELD)

    async def save_openai_model(self, account):
        model = {
            "id": "existing-model",
            "provider_source_id": "OpenAI Subscribe",
            "oauth_account_id": account,
        }
        async with asyncio.timeout(2):
            await self.service.update_provider("existing-model", model)
        return model

    def assert_other_hook_reached(self, *names):
        """The other plugin's wrapper stayed in the call chain for every call."""
        for name in names:
            self.assertIn(name, self.other.calls)

    async def assert_openai_callbacks_retired(self, remove):
        """No OpenAI callback runs, even from inside the other plugin's chain."""
        remove()
        sources = deepcopy(self.conf["provider_sources"])
        self.other.calls.clear()
        renamed = await self.save_openai_source(id="Subscription renamed")
        self.assertEqual(self.conf["provider_sources"][0], renamed)
        self.assertIsNone(self.openai_schema_field())
        model = await self.save_openai_model("missing-account")
        self.manager.update_provider.assert_awaited_with("existing-model", model)
        self.assert_other_hook_reached(
            "upsert_provider_source", "get_provider_schema", "update_provider"
        )
        self.conf["provider_sources"] = sources

    async def assert_openai_callbacks_active(self):
        """Every OpenAI callback still protects the subscription records."""
        accounts = deepcopy(self.registry.gateway()["oauth_accounts"])
        routing = deepcopy(self.registry.gateway()["oauth_routing"])
        self.other.calls.clear()
        with self.assertRaises(ValueError):
            await self.save_openai_source(id="Subscription renamed")
        await self.save_openai_source(
            oauth_accounts=[], oauth_routing={}, proxy="http://updated:8080"
        )
        gateway = self.registry.gateway()
        self.assertEqual(gateway["id"], "OpenAI Subscribe")
        self.assertEqual(gateway["oauth_accounts"], accounts)
        self.assertEqual(gateway["oauth_routing"], routing)
        self.assertEqual(gateway["proxy"], "http://updated:8080")
        self.assertIsNotNone(self.openai_schema_field())
        with self.assertRaises(fixtures.store.CredentialSourceError):
            await self.save_openai_model("missing-account")
        # The other plugin keeps its own source, model bindings and hook.
        source = await self.save_other_source(key="other-key")
        self.assertEqual(self.conf["provider_sources"][-1], source)
        await self.service.update_provider(
            "other-model", {"id": "other-model", "provider_source_id": OTHER_SOURCE}
        )
        self.assert_other_hook_reached(
            "upsert_provider_source", "get_provider_schema", "update_provider"
        )

    async def test_uninstall_inside_another_plugins_chain_retires_every_callback(self):
        await self.prepare()
        installers = {"openai": self.install_openai, "other": self.install_other}
        for order in (("openai", "other"), ("other", "openai")):
            with self.subTest(order=order):
                removers = {name: installers[name]() for name in order}
                try:
                    await self.assert_openai_callbacks_active()
                    await self.assert_openai_callbacks_retired(removers["openai"])
                    # Reinstalling after an uninstall restores exactly one callback.
                    removers["openai"] = self.install_openai()
                    await self.assert_openai_callbacks_active()
                finally:
                    for remove in removers.values():
                        remove()

    async def test_alternating_reloads_keep_one_current_callback(self):
        await self.prepare()
        for inherits_markers in (False, True):
            with self.subTest(inherits_markers=inherits_markers):
                self.other = CoexistingPlugin(inherits_markers=inherits_markers)
                removers = {
                    "openai": self.install_openai(),
                    "other": self.install_other(),
                }
                try:
                    for _ in range(3):
                        for name in ("openai", "other"):
                            removers[name]()
                            removers[name] = (
                                self.install_openai()
                                if name == "openai"
                                else self.install_other()
                            )
                            await self.assert_openai_callbacks_active()
                finally:
                    for remove in removers.values():
                        remove()


if __name__ == "__main__":
    unittest.main()
