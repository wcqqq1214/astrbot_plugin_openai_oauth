"""Regression checks for the Providers sidebar icon in the WebUI.

Run with the AstrBot checkout's virtualenv (see docs/development.md):
    /path/to/AstrBot/.venv/bin/python tests/run_tests.py view_icon_test.py
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

REPO_ROOT = os.path.abspath(
    os.environ.get("ASTRBOT_ROOT")
    or os.path.join(os.path.dirname(__file__), "..", "..", "AstrBot")
)
sys.path.insert(0, REPO_ROOT)
os.chdir(REPO_ROOT)

plugin = importlib.import_module("data.plugins.astrbot_plugin_openai_oauth.main")

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
ICON_SUFFIXES = {".png", ".webp", ".svg"}
FAILED: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILED.append(message)


def _host_view_spec():
    """Return the host's ViewSpec class, or None when it has none."""
    try:
        from astrbot.core.message.interactive_ui import ViewSpec
    except ImportError:
        return None
    return ViewSpec


def _declared_views() -> list[dict]:
    metadata = yaml.safe_load((PLUGIN_ROOT / "metadata.yaml").read_text("utf-8"))
    return metadata["views"]


def _supports_icons() -> bool:
    view_spec = _host_view_spec()
    return view_spec is not None and "icon" in view_spec.model_fields


def _host_views() -> list:
    """Build views the way the host loads them from metadata.yaml."""
    view_spec = _host_view_spec()
    declarations = _declared_views()
    if view_spec is None:
        return [SimpleNamespace(name=view["name"]) for view in declarations]
    return [view_spec.model_validate(view) for view in declarations]


def _load_star():
    return SimpleNamespace(name=plugin.PLUGIN_NAME, views=_host_views())


def _context(star):
    return SimpleNamespace(
        get_registered_star=lambda name: star if name == plugin.PLUGIN_NAME else None
    )


def test_metadata_declares_providers_without_icon() -> None:
    print("\n=== Metadata declares the Providers view ===")
    declarations = {view["name"]: view for view in _declared_views()}
    check("providers" in declarations, "metadata.yaml declares the providers view")
    providers = declarations.get("providers", {})
    check(
        providers.get("target") == "plugin_page",
        "the providers view targets plugin_page",
    )
    check(
        all("icon" not in view for view in _declared_views()),
        "metadata.yaml leaves the icon out so older hosts can load the plugin",
    )
    view_spec = _host_view_spec()
    if view_spec is None:
        print("[SKIP] host has no ViewSpec; view declarations are ignored")
        return
    try:
        for view in _declared_views():
            view_spec.model_validate(view)
        check(True, "every declared view validates against the host ViewSpec")
    except ValueError as exc:
        check(False, f"declared views validate against the host ViewSpec: {exc}")


def test_icon_is_applied_only_when_supported() -> None:
    print("\n=== Sidebar icon injection ===")
    icon_path = PLUGIN_ROOT / plugin.PROVIDERS_VIEW_ICON
    check(icon_path.is_file(), "the sidebar icon ships with the plugin")
    check(
        icon_path.suffix.lower() in ICON_SUFFIXES,
        "the sidebar icon uses a format the dashboard serves",
    )

    view_spec = _host_view_spec()
    supported = _supports_icons()

    star = _load_star()
    plugin.apply_providers_view_icon(_context(star))
    providers = next(view for view in star.views if view.name == "providers")
    image_progress = next(view for view in star.views if view.name == "image_progress")
    if supported:
        check(
            providers.icon == plugin.PROVIDERS_VIEW_ICON,
            "a supporting host gets the Providers sidebar icon",
        )
    else:
        check(
            getattr(providers, "icon", None) is None,
            "a host without icon support keeps the icon-free declaration",
        )
    check(
        getattr(image_progress, "icon", None) is None,
        "the chat-message view never gets a sidebar icon",
    )

    # Hosts that predate ViewSpec must not fail the import inside the helper.
    star = _load_star()
    with mock.patch.dict(sys.modules, {"astrbot.core.message.interactive_ui": None}):
        plugin.apply_providers_view_icon(_context(star))
    check(
        not any(getattr(view, "icon", None) for view in star.views),
        "a host without the view module leaves every declaration untouched",
    )

    if view_spec is None:
        return
    star = _load_star()
    with mock.patch.object(view_spec, "model_fields", {"name": object}):
        plugin.apply_providers_view_icon(_context(star))
    check(
        not any(getattr(view, "icon", None) for view in star.views),
        "a host whose ViewSpec rejects extra fields leaves declarations untouched",
    )


def test_plugin_startup_applies_the_icon_to_the_registered_star() -> None:
    print("\n=== Plugin startup wiring ===")
    from astrbot.core.star.star import star_registry

    runtime = importlib.import_module(f"{plugin.__package__}.src.runtime")
    web_api = importlib.import_module(f"{plugin.__package__}.src.web_api")
    star = next(s for s in star_registry if s.name == plugin.PLUGIN_NAME)
    original_views = star.views
    # The host assigns metadata.views before it instantiates the plugin class.
    star.views = _host_views()
    context = SimpleNamespace(
        get_registered_star=lambda name: star if name == plugin.PLUGIN_NAME else None,
        register_web_api=lambda *route: None,
    )
    try:
        # Only the icon wiring is under test; skip runtime setup and route
        # registration so the constructor installs no host hooks.
        with (
            mock.patch.object(runtime, "configure"),
            mock.patch.object(web_api, "register_routes"),
        ):
            plugin.OpenAI_OAuth_Plugin(context, config={})
        providers = next(view for view in star.views if view.name == "providers")
        if _supports_icons():
            check(
                providers.icon == plugin.PROVIDERS_VIEW_ICON,
                "plugin startup gives the registered Providers view its icon",
            )
        else:
            check(
                getattr(providers, "icon", None) is None,
                "plugin startup leaves declarations icon-free on older hosts",
            )
    finally:
        star.views = original_views


def test_icon_is_served_for_the_providers_view() -> None:
    print("\n=== Signed icon delivery ===")
    if not _supports_icons():
        print("[SKIP] host does not serve view icons")
        return
    from astrbot.dashboard.services.plugin_page_service import PluginPageService

    star = _load_star()
    star.root_dir_name = PLUGIN_ROOT.name
    star.reserved = False
    star.activated = True
    star.i18n = {}
    plugin.apply_providers_view_icon(_context(star))

    service = PluginPageService(
        SimpleNamespace(
            plugin_store_path=str(PLUGIN_ROOT.parent),
            reserved_plugin_path=str(PLUGIN_ROOT.parent),
        )
    )
    service._jwt_secret = lambda: "view-icon-test-secret"
    service.get_plugin_metadata_by_name = lambda name: star
    # The plugin keeps the Providers view under pages/ instead of views/.
    service.resolve_plugin_pages_root = lambda plugin: asyncio.sleep(
        0, result=PLUGIN_ROOT / "pages"
    )

    page = asyncio.run(service.serialize_plugin_page(star, "providers"))
    check(page is not None, "the Providers view is listed as a standalone page")
    icon_url = (page or {}).get("icon_url", "")
    check(
        icon_url.startswith("/api/v1/plugins/"), "the listing carries a signed icon URL"
    )
    path, media_type = service.get_plugin_page_icon(
        plugin.PLUGIN_NAME, "providers", icon_url.rsplit("/", 1)[-1]
    )
    check(
        path == (PLUGIN_ROOT / plugin.PROVIDERS_VIEW_ICON).resolve(),
        "the signed URL resolves to the bundled icon",
    )
    check(
        media_type == "image/svg+xml",
        "the icon is served with its image media type",
    )


def main() -> int:
    test_metadata_declares_providers_without_icon()
    test_icon_is_applied_only_when_supported()
    test_plugin_startup_applies_the_icon_to_the_registered_star()
    test_icon_is_served_for_the_providers_view()
    print()
    if FAILED:
        print(f"=== View icon regressions failed: {len(FAILED)} assertion(s) ===")
        for failure in FAILED:
            print(f"  - {failure}")
        return 1
    print("=== View icon regressions passed ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
