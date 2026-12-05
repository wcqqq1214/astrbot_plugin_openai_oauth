"""Expose subscription account bindings in AstrBot's model editor."""

from copy import deepcopy
from functools import wraps
from inspect import signature

FIELD = "oauth_account_id"
_ORIGINAL = "_openai_subscribe_model_original"
_OWNER = "_openai_subscribe_model_hook_owner"


def own_original(current):
    """Unwrap this plugin's own wrapper, not a marker another plugin copied."""
    if current is None or getattr(current, _OWNER, None) is not current:
        return current
    return getattr(current, _ORIGINAL)


def install(coordinator):
    from astrbot.dashboard.services.config_service import ProviderConfigService

    originals = {}
    wrappers = {}
    active = True

    def owned(model):
        return model.get("provider_source_id") == coordinator.default_source_id

    def decorate(model):
        if owned(model):
            model.setdefault(
                FIELD,
                coordinator.providers.routing().get("models", {}).get(model["id"], ""),
            )

    original_schema = own_original(ProviderConfigService.get_provider_schema)

    def schema(service):
        result = original_schema(service)
        if not active or service.config is not coordinator.config():
            return result
        result = deepcopy(result)
        accounts = coordinator.providers.owned()
        result["config_schema"]["provider"]["items"][FIELD] = {
            "type": "string",
            "description": "绑定账号 / Account",
            "hint": "留空使用默认账号 / Leave blank to use the default account.",
            "options": [""] + [a["id"] for a in accounts],
            "labels": ["默认账号 / Default account"]
            + [a.get("name") or a["id"] for a in accounts],
            "invisible": len(accounts) < 2,
            "condition": {"provider_source_id": coordinator.default_source_id},
        }
        for model in result["providers"]:
            decorate(model)
        return result

    wrappers["get_provider_schema"] = schema
    originals["get_provider_schema"] = original_schema

    for name in ("create_provider", "update_provider"):
        original = own_original(getattr(ProviderConfigService, name))
        originals[name] = original

        def wrap(original, name):
            @wraps(original)
            async def save(service, *args, **kwargs):
                if not active or service.config is not coordinator.config():
                    return await original(service, *args, **kwargs)
                bound = signature(original).bind(service, *args, **kwargs)
                config = bound.arguments["config"]
                source_id = bound.arguments.get("source_id")
                current = next(
                    (
                        m
                        for m in coordinator.config().get("provider", [])
                        if m.get("id") == bound.arguments.get("provider_id")
                    ),
                    {},
                )
                if not (
                    owned(config)
                    or owned(current)
                    or source_id == coordinator.default_source_id
                ):
                    return await original(service, *args, **kwargs)
                async with coordinator.providers.lock:
                    if coordinator.check_write is not None:
                        coordinator.check_write()
                    account = config.get(FIELD)
                    if account is not None and not isinstance(account, str):
                        raise ValueError("Invalid subscription account ID.")
                    if account:
                        coordinator.source(account)
                    return await original(service, *args, **kwargs)

            return save

        wrappers[name] = wrap(original, name)

    for name, wrapper in wrappers.items():
        setattr(wrapper, _ORIGINAL, originals[name])
        setattr(wrapper, _OWNER, wrapper)
        setattr(ProviderConfigService, name, wrapper)

    def remove():
        nonlocal active
        # A plugin that wrapped these hooks later keeps them in the call chain,
        # so retire each wrapper in place instead of relying on the attribute.
        active = False
        for name, wrapper in wrappers.items():
            if getattr(ProviderConfigService, name) is wrapper:
                setattr(ProviderConfigService, name, originals[name])

    return remove
