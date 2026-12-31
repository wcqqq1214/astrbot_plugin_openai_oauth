"""Keep provider-specific media and tools scoped across AstrBot fallback and reloads."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from contextlib import aclosing
from copy import copy
from functools import wraps
from importlib import import_module
from importlib.util import find_spec
from weakref import WeakKeyDictionary

from astrbot.api import logger
from astrbot.core.agent.message import ImageURLPart
from astrbot.core.message.components import Video
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.utils.media_utils import resolve_media_ref_to_base64_data

from .image_input import (
    image_metadata,
    prepare_original_ref,
    preserve_original_detail,
    with_image_metadata,
)

_STATE_ATTR = "_openai_subscribe_image_bridge_state"
_MONTAGE_STATUS = "; animation converted to a 3x3 frame montage]"
_MONTAGE_ADVICE = (
    "<system_notice>\n"
    "Images labeled as animation montages contain frames in reading order. "
    "Treat them as animations; do not mention the conversion or frame layout.\n"
    "</system_notice>"
)


def _preserve_history_details(message):
    if not isinstance(message, dict) or not isinstance(
        content := message.get("content"), list
    ):
        return message
    parts = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            image = part.get("image_url")
            if isinstance(image, dict):
                part = {**part, "image_url": preserve_original_detail(image)}
        parts.append(part)
    return {**message, "content": parts}


def _preserve_request_details(request):
    preserved = copy(request)
    preserved.contexts = [
        _preserve_history_details(message) for message in request.contexts or []
    ]
    parts = []
    for part in request.extra_user_content_parts:
        if isinstance(part, dict) and part.get("type") == "image_url":
            image = part.get("image_url")
            if isinstance(image, dict):
                data = {**part, "image_url": preserve_original_detail(image)}
                part = ImageURLPart.model_validate(data)
                if data.get("_no_save"):
                    part.mark_as_temp()
        parts.append(part)
    preserved.extra_user_content_parts = parts
    if (
        preserved.contexts == request.contexts
        and parts == request.extra_user_content_parts
    ):
        return request
    return preserved


async def _capture_variants(request, message, originals):
    content = message.get("content")
    if not isinstance(content, list):
        return message
    refs = []
    for part in request.extra_user_content_parts:
        if isinstance(part, ImageURLPart):
            refs.append(part.image_url.url)
        elif isinstance(part, dict) and part.get("type") == "image_url":
            refs.append(part["image_url"]["url"])
    refs.extend(request.image_urls)
    # Assemble in the same visual order as ProviderRequest.assemble_context.
    captured = dict(message)
    captured["content"] = [dict(part) for part in content]
    image_parts = [
        part for part in captured["content"] if part.get("type") == "image_url"
    ]
    if len(refs) == len(image_parts):
        origins = [originals.get(ref) for ref in refs]
    else:
        # A source can disappear while assembling another image. Match surviving
        # images by their actual bytes instead of shifting positional metadata.
        by_url = defaultdict(deque)
        for ref in refs:
            resolved = await resolve_media_ref_to_base64_data(ref, media_type="image")
            if resolved is not None:
                by_url[resolved.to_data_url()].append(originals.get(ref))
        origins = []
        for part in image_parts:
            candidates = by_url.get(part["image_url"]["url"])
            origins.append(candidates.popleft() if candidates else None)
    prepared = {}
    for origin, part in zip(origins, image_parts):
        if origin is None:
            continue
        original, montage = origin
        image = part["image_url"]
        metadata = image_metadata(image.get("id")) or {}
        detail = metadata.get("detail", image.get("detail"))
        key = (original, detail)
        if key not in prepared:
            prepared[key] = await prepare_original_ref(original, detail)
        if url := prepared[key]:
            part["image_url"] = with_image_metadata(
                image, detail=detail, url=url, montage=original if montage else None
            )
    return captured


def shape_messages(messages, *, codex: bool):
    """Select image variants in a copy belonging to the current provider call."""
    shaped = []
    for message in messages:
        message = message.model_dump() if hasattr(message, "model_dump") else message
        if not isinstance(message, dict) or not isinstance(
            content := message.get("content"), list
        ):
            shaped.append(message)
            continue
        parts = []
        montages = set()
        for part in content:
            image = part.get("image_url") if isinstance(part, dict) else None
            metadata = (
                image_metadata(image.get("id")) if isinstance(image, dict) else None
            )
            if metadata is not None:
                image = {**image, "id": metadata.get("id")}
                if codex:
                    if url := metadata.get("url"):
                        image["url"] = url
                    if detail := metadata.get("detail"):
                        image["detail"] = detail
                    if montage := metadata.get("montage"):
                        montages.add(montage)
                part = {**part, "image_url": image}
            parts.append(part)
        if montages:
            suffixes = tuple(
                f": original path {ref}{_MONTAGE_STATUS}" for ref in montages
            )
            parts = [
                {**part, "text": part["text"].removesuffix(_MONTAGE_STATUS) + "]"}
                if part.get("type") == "text"
                and part.get("text", "").endswith(suffixes)
                else part
                for part in parts
            ]
            if not any(
                part.get("text", "").endswith(_MONTAGE_STATUS) for part in parts
            ):
                parts = [part for part in parts if part.get("text") != _MONTAGE_ADVICE]
        shaped.append({**message, "content": parts})
    return shaped


class ImageBridgeCompatibilityError(RuntimeError):
    """A required AstrBot image bridge hook is unavailable."""


def install(provider_type: str):
    """Enable stable dispatchers without removing another plugin's wrappers."""
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.agent.tool import ToolSet

    from . import oauth, runtime, video_input
    from .image_generation import (
        EDIT_TOOL_NAME,
        ToolInvocation,
        tool_invocation,
        turn_deliveries,
    )
    from .image_generation import TOOL_NAME as IMAGE_TOOL_NAME
    from .scoped_search import TOOL_NAME, ScopedSearchTool, current_search

    state = getattr(ToolLoopAgentRunner, _STATE_ATTR, None)
    first_install = state is None
    if first_install:
        state = {"active": False, "previews": WeakKeyDictionary()}

    legacy_module = "astrbot.core.astr_main_agent"
    astr_main_agent = import_module(legacy_module) if find_spec(legacy_module) else None
    if hasattr(astr_main_agent, "_compress_image_for_provider"):
        targets = [
            (astr_main_agent, "_compress_image_for_provider", "compress", first_install)
        ]
    else:
        from astrbot.core.utils import image_input

        targets = [(image_input, "prepare_model_image", "prepare", first_install)]
    targets.extend(
        [
            (
                Video,
                "convert_to_file_path",
                "resolve_video",
                "resolve_video" not in state,
            ),
            (ToolLoopAgentRunner, "reset", "reset", first_install),
            (ToolLoopAgentRunner, "step", "search_step", "search_step" not in state),
            (
                ToolLoopAgentRunner,
                "_func_tool_for_provider",
                "provider_tools",
                "provider_tools" not in state,
            ),
            (ProviderRequest, "assemble_context", "assemble", first_install),
            (
                ToolLoopAgentRunner,
                "_sanitize_contexts_for_provider",
                "sanitize",
                first_install,
            ),
            (
                ToolLoopAgentRunner,
                "_handle_function_tools",
                "tool_scope",
                not state.get("draw_patched"),
            ),
        ]
    )
    # Both hooks must be available so the internal marker never reaches the UI.
    fallback_hooks = ("_iter_llm_responses", "_iter_llm_responses_with_fallback")
    if all(
        callable(getattr(ToolLoopAgentRunner, name, None)) for name in fallback_hooks
    ):
        for name in fallback_hooks:
            targets.append((ToolLoopAgentRunner, name, name, name not in state))
    if hasattr(ToolLoopAgentRunner, "_resolve_tool_exec"):
        targets.append(
            (
                ToolLoopAgentRunner,
                "_resolve_tool_exec",
                "tool_requery",
                not state.get("draw_patched"),
            )
        )
    resolved = []
    for target, name, handler, needed in targets:
        original = getattr(target, name, None)
        if not callable(original):
            raise ImageBridgeCompatibilityError(
                f"Unavailable image bridge hook: {name}"
            )
        if needed:
            resolved.append((target, name, handler, original))

    def dispatcher(original, handler):
        if asyncio.iscoroutinefunction(original):

            @wraps(original)
            async def dispatch(*args, **kwargs):
                if state["active"] or handler in {"prepare", "compress"}:
                    return await state[handler](original, *args, **kwargs)
                return await original(*args, **kwargs)
        else:

            @wraps(original)
            def dispatch(*args, **kwargs):
                if (
                    handler in fallback_hooks
                    and args
                    and getattr(args[0], "streaming", True)
                ):
                    return original(*args, **kwargs)
                if state["active"] or handler == "sanitize":
                    return state[handler](original, *args, **kwargs)
                return original(*args, **kwargs)

        return dispatch

    def remember(preview, original, montage=False):
        if preview != original and (task := asyncio.current_task()) is not None:
            state["previews"].setdefault(task, {})[preview] = (original, montage)

    async def prepare(original, *args, **kwargs):
        result = await original(*args, **kwargs)
        if result is not None:
            preview, montage, _, ref = result
            remember(preview, ref, montage)
        return result

    async def compress(original, ref, *args, **kwargs):
        preview = await original(ref, *args, **kwargs)
        remember(preview, ref)
        return preview

    resolved_videos = state.setdefault("resolved_videos", WeakKeyDictionary())

    async def resolve_video(original, self, *args, **kwargs):
        # Keep the core resolver's result local to the task building the request.
        path = await original(self, *args, **kwargs)
        if (task := asyncio.current_task()) is not None:
            resolved_videos.setdefault(task, {})[id(self)] = (self, path)
        return path

    async def reset(original, runner, provider, request, *args, **kwargs):
        request = _preserve_request_details(request)
        candidates = (provider, *(kwargs.get("fallback_providers") or ()))
        runner._codex_image_deliveries = {}
        runner._codex_scoped_search = None
        runner._codex_video = None
        runner._codex_file_audio = {}
        codex = [
            p for p in candidates if p.provider_config.get("type") == provider_type
        ]
        if codex:
            runner._codex_primary = provider
            added = []
            if runtime.native_web_search_enabled():
                runner._codex_scoped_search = ScopedSearchTool()
                added.append(runner._codex_scoped_search)
            context = args[0] if args else kwargs.get("run_context")
            event = getattr(getattr(context, "context", None), "event", None)
            task = asyncio.current_task()
            videos, runner._codex_file_audio = video_input.attachments(
                event, request, resolved_videos.get(task, {}) if task else {}
            )
            tools = request.func_tool.tools if request.func_tool else []
            if (
                videos
                and not any(t.name == video_input.TOOL_NAME for t in tools)
                and any(
                    video_input.available(p, request.model if p is provider else None)
                    for p in codex
                )
            ):
                runner._codex_video = video_input.VideoView(videos)
                added.append(runner._codex_video)
            if added:
                request = copy(request)
                # Preserve request-local schemas and stream observers. Neither
                # the host's list nor the authorized tool identities may change.
                scoped = (
                    copy(request.func_tool)
                    if request.func_tool is not None
                    else ToolSet()
                )
                scoped.tools = [*tools, *added]
                request.func_tool = scoped
        return await original(runner, provider, request, *args, **kwargs)

    def provider_tools(original, runner):
        search = getattr(runner, "_codex_scoped_search", None)
        if search is not None:
            # AstrBot numbers accepted follow-ups and removes them from the queue
            # when it includes them in the model's input.
            consumed = runner._follow_up_seq - len(runner._pending_follow_ups)
            if consumed != search.consumed_follow_ups:
                search.consumed_follow_ups = consumed
                search.called = False
                search.links_only_delivery = None
        tools = original(runner)
        codex = runner.provider.provider_config.get("type") == provider_type
        if tools and tools.get_tool(TOOL_NAME) and not codex:
            tools = copy(tools)
            tools.remove_tool(TOOL_NAME)
        if (
            tools
            and getattr(runner, "_codex_video", None) is not None
            and (
                not codex
                or not video_input.available(
                    runner.provider,
                    runner.req.model
                    if runner.provider is runner._codex_primary
                    else None,
                )
            )
        ):
            tools = copy(tools)
            tools.remove_tool(video_input.TOOL_NAME)
        return tools

    async def assemble(original, request):
        message = await original(request)
        task = asyncio.current_task()
        originals = state["previews"].get(task, {}) if task is not None else {}
        return await _capture_variants(request, message, originals)

    def sanitize(original, runner, messages):
        codex = (
            state["active"]
            and runner.provider.provider_config.get("type") == provider_type
        )
        shaped = shape_messages(original(runner, messages), codex=codex)
        files = getattr(runner, "_codex_file_audio", None)
        if not codex or not files:
            return shaped
        model = runner.req.model if runner.provider is runner._codex_primary else None
        if not oauth.supports_audio(
            runner.provider._effective_model({"model": model}),
            runner.provider.provider_config,
        ):
            return shaped
        # Attach only to the provider copy, after the latest matching notice.
        # History and fallback providers share the original runner messages.
        remaining = dict(files)
        for message in reversed(shaped):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            parts = message.get("content")
            if not isinstance(parts, list):
                continue
            for i in range(len(parts) - 1, -1, -1):
                part = parts[i]
                if not isinstance(part, dict) or part.get("type") != "text":
                    continue
                if path := remaining.pop(part.get("text"), None):
                    parts.insert(
                        i + 1, {"type": "audio_url", "audio_url": {"url": path}}
                    )
                    if not remaining:
                        return shaped
        return shaped

    async def tool_requery(original, runner, response, *args, **kwargs):
        result = await original(runner, response, *args, **kwargs)
        # The runner copies the new tool calls onto the original response.
        response._codex_image_account = getattr(result[0], "_codex_image_account", None)
        return result

    async def bound_items(stream, variable, value):
        async with aclosing(stream):
            while True:
                token = variable.set(value)
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    return
                finally:
                    variable.reset(token)
                yield item

    def search_step(original, runner, *args, **kwargs):
        stream = bound_items(
            original(runner, *args, **kwargs),
            current_search,
            getattr(runner, "_codex_scoped_search", None),
        )

        stream = bound_items(
            stream, video_input.current_video, getattr(runner, "_codex_video", None)
        )
        return bound_items(
            stream, turn_deliveries, getattr(runner, "_codex_image_deliveries", None)
        )

    def tool_scope(original, runner, request, response, *args, **kwargs):
        binding = getattr(response, "_codex_image_account", None)
        invocation = (
            ToolInvocation(
                binding,
                runner.run_context.tool_call_timeout,
                response.tools_call_ids[0]
                if response.tools_call_name
                in ([IMAGE_TOOL_NAME], [EDIT_TOOL_NAME], [TOOL_NAME])
                and response.tools_call_ids
                else None,
            )
            if binding is not None
            else None
        )
        return bound_items(
            original(runner, request, response, *args, **kwargs),
            tool_invocation,
            invocation,
        )

    async def preserve_interrupt(original, runner, *args, **kwargs):
        # Non-streaming AstrBot discards provider chunks before deciding whether
        # to retry. Restore the delivery signal only for this plugin's errors.
        async with aclosing(original(runner, *args, **kwargs)) as responses:
            async for response in responses:
                if (
                    response.role == "err"
                    and not response.is_chunk
                    and getattr(response, "_codex_delivery_unknown", False)
                    and runner.provider.provider_config.get("type") == provider_type
                ):
                    marker = copy(response)
                    marker.is_chunk = True
                    marker._codex_internal = True
                    yield marker
                yield response

    async def hide_marker(original, runner, *args, **kwargs):
        async with aclosing(original(runner, *args, **kwargs)) as responses:
            async for response in responses:
                if not getattr(response, "_codex_internal", False):
                    yield response

    generation = object()
    handlers = {
        "active": True,
        "draw_patched": True,
        "generation": generation,
        "prepare": prepare,
        "compress": compress,
        "resolve_video": resolve_video,
        "reset": reset,
        "search_step": search_step,
        "_iter_llm_responses": preserve_interrupt,
        "_iter_llm_responses_with_fallback": hide_marker,
        "assemble": assemble,
        "provider_tools": provider_tools,
        "sanitize": sanitize,
        "tool_scope": tool_scope,
        "tool_requery": tool_requery,
    }

    patches = [
        (target, name, original, dispatcher(original, handler))
        for target, name, handler, original in resolved
    ]
    if first_install:
        state.update({**handlers, "active": False})
    applied = []
    try:
        for target, name, original, dispatch in patches:
            setattr(target, name, dispatch)
            applied.append((target, name, original, dispatch))
        if first_install:
            setattr(ToolLoopAgentRunner, _STATE_ATTR, state)
    except Exception:
        for target, name, original, dispatch in reversed(applied):
            if getattr(target, name, None) is dispatch:
                setattr(target, name, original)
        raise
    state.update(handlers)
    logger.info(
        "OpenAI Subscribe image bridge enabled: %s",
        ", ".join(name for _, name, _, _ in targets),
    )

    def remove():
        if state["generation"] is generation:
            state["active"] = False

    return remove
