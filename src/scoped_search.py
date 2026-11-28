"""Codex /alpha/search for existing images and explicitly scoped web queries."""

from __future__ import annotations

import asyncio
import json
import re
from contextvars import ContextVar
from importlib.util import find_spec
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.platform import MessageType
from astrbot.core.platform.sources.kook.kook_event import KookEvent
from astrbot.core.platform.sources.kook.kook_types import KookApiPaths, KookMessageType

if find_spec("astrbot.core.astr_agent_runtime") is not None:
    from astrbot.core.astr_agent_runtime.tools.web_search_tools import (
        WEB_SEARCH_TOOL_NAMES,
    )
else:
    from astrbot.core.tools.web_search_tools import WEB_SEARCH_TOOL_NAMES

from . import bot_citations, chatui_citations, image_generation, messages, runtime
from .credential_store import CredentialError

TOOL_NAME = "codex_search"
_RESULT_LIMIT = 6
_ALTERNATE_SEARCH_TOOLS = {
    name
    for name in WEB_SEARCH_TOOL_NAMES
    if name.startswith(("web_search_", "image_search_"))
}

# One instance belongs to one runner. A forced final response can clear its ToolSet.
current_search: ContextVar[ScopedSearchTool | None] = ContextVar(
    "codex_scoped_search", default=None
)


def request_tools(tools: list[dict], *, automatic: bool) -> list[dict]:
    hosted = {"web_search", "web_search_preview"}
    search = current_search.get()
    if search is not None and search.called:
        return [
            tool
            for tool in tools
            if tool["type"] not in hosted
            and tool.get("name") != TOOL_NAME
            and tool.get("name") not in _ALTERNATE_SEARCH_TOOLS
        ]
    if automatic and any(tool.get("name") == TOOL_NAME for tool in tools):
        # Keep specialist tools such as page extraction and finance lookups.
        tools = [
            tool for tool in tools if tool.get("name") not in _ALTERNATE_SEARCH_TOOLS
        ]
    if any(tool["type"] in hosted for tool in tools):
        return tools
    return [*tools, {"type": "web_search", "external_web_access": True}]


def routing_instructions(tools: list[dict]) -> str:
    search = current_search.get()
    if search is not None and search.called:
        return (
            "This lookup is complete. Reply from its tool result; if empty or unsuccessful, "
            "say so. If the tool confirmed delivery, acknowledge only the links listed for each "
            "photo, including a source page only when that photo has a source_url. For requested "
            "descriptions, use the supplied captions and refer to the delivered photos by number "
            "or title without repeating links. Otherwise keep the delivery confirmation brief. "
            "For web results, cite only returned sources. Only take another action, including generating an image, "
            "if the current user message explicitly requested that additional action."
        )
    if any(tool.get("name") == TOOL_NAME for tool in tools):
        return (
            "For ordinary web lookups, use the built-in web_search directly. For existing images "
            "or an explicit domain or time restriction, use codex_search with structured arguments. "
            "Choose one route for this lookup, using only the current request's restrictions. "
            "Generate a new image only when the current user message asks to draw one."
        )
    return ""


def _domains(values: list[str]) -> list[str]:
    if not isinstance(values, list) or len(values) > 20:
        raise ValueError("At most 20 domains are supported")
    hosts = []
    for value in values:
        site = value.strip()
        if "://" in site:
            site = urlsplit(site).netloc
        host = site.lower().partition("/")[0]
        if not host or any(c.isspace() or c in "\"'" for c in host):
            raise ValueError("Invalid search domain")
        hosts.append(host)
    return hosts


def _request_body(
    model: str,
    query: str,
    images: bool,
    allowed_domains: list[str] | None,
    blocked_domains: list[str] | None,
    recency_days: int | None,
) -> dict:
    item = {"q": query}
    settings = {"allowed_callers": ["direct"], "external_web_access": True}
    filters = {}
    if allowed_domains:
        item["domains"] = filters["allowed_domains"] = _domains(allowed_domains)
    if blocked_domains:
        filters["blocked_domains"] = _domains(blocked_domains)
    if filters:
        settings["filters"] = filters
    if recency_days is not None:
        if type(recency_days) is not int or not 1 <= recency_days <= 3650:
            raise ValueError("Recency must be between 1 and 3650 days")
        item["recency"] = recency_days
    if images:
        settings["image_settings"] = {"max_results": _RESULT_LIMIT, "caption": True}
    return {
        "id": str(uuid4()),
        "model": model,
        "commands": {"image_query" if images else "search_query": [item]},
        "settings": settings,
        "max_output_tokens": 10000,
    }


def _published_within(label: str, days: int) -> bool:
    # Codex gives rounded ages. Accept only buckets entirely within the window.
    named = {
        "today": 1,
        "yesterday": 2,
        "last week": 14,
        "last month": 62,
        "last year": 732,
    }
    if label in named:
        return named[label] <= days
    age = re.fullmatch(
        r"(\d+)(?:\.(\d+))? (second|minute|hour|day|week|month|year)s? ago", label
    )
    if not age:
        return False
    whole, fraction, unit = age.groups()
    scale = 10 ** len(fraction or "")
    upper = int(whole + (fraction or "")) + 1
    # Use the longest calendar month/year for coarse labels.
    seconds = {
        "second": 1,
        "minute": 60,
        "hour": 3600,
        "day": 86400,
        "week": 7 * 86400,
        "month": 31 * 86400,
        "year": 366 * 86400,
    }
    return upper * seconds[unit] <= days * 86400 * scale


def _results(reply: dict, images: bool, recency_days: int | None = None) -> list[dict]:
    by_ref = {
        r["ref_id"]: r
        for r in reply.get("results", [])
        if r.get("ref_id") and r.get("url")
    }
    hits = []
    # The 80-dash separator can immediately follow the previous caption.
    for block in re.split(r"(?<!-)-{80}\n", reply["output"]):
        heading, _, rest = block.strip().partition("\n")
        title, sep, url = heading.rpartition(" (")
        if not sep or not url.endswith(")"):
            title, url = heading, ""
        else:
            url = url[:-1]
        mark = re.search(r"\ue202([^\ue201]+)\ue201", rest)
        result = by_ref.get(mark[1], {}) if mark else {}
        if mark:
            rest = rest[mark.end() :]
        body = re.sub(r"^\[wordlim:[^\]]*\]\s*", "", rest.strip())
        title = re.sub(
            r"\ue200cite\ue202([^\ue201]*)\ue201", r"\1", result.get("title") or title
        )
        url = result.get("url") or url
        hit = {"title": title} if title else {}
        if url.startswith(("https://", "http://")):
            hit["source_url"] = url
        if recency_days is not None:
            published = re.match(r"Published: ([^;\n]+);\s*", body)
            if not published or not _published_within(published[1], recency_days):
                continue
            hit["published"] = published[1]
            if images:
                body = re.sub(r"^Crawled: [^;\n]+;\s*", "", body[published.end() :])
        if images:
            prefix = "Image URL:"
            if not body.startswith(prefix):
                continue
            # Keep URL fragments before the caption delimiter, e.g. map.svg#night# Night map.
            image = re.fullmatch(
                r"(https?://\S+)(?:#(.*))?", body[len(prefix) :].strip(), re.DOTALL
            )
            if not image:
                continue
            original, caption = image.groups(default="")
            hit["image_url"] = original
            if caption := caption.strip():
                hit["caption"] = caption
        elif "source_url" in hit:
            hit["snippet"] = (body or result.get("snippet", ""))[:1500]
        else:
            continue
        hits.append(hit)
        if len(hits) == _RESULT_LIMIT:
            break
    return hits


async def _send_kook_image_links(event: KookEvent, text: str) -> bool:
    # KookEvent.send converts a rejected text message into a separate error message.
    endpoint = (
        KookApiPaths.DIRECT_MESSAGE_CREATE
        if event.astrbot_message_type == MessageType.FRIEND_MESSAGE
        else KookApiPaths.CHANNEL_MESSAGE_CREATE
    )
    payload = {
        "target_id": event.channel_id,
        "type": KookMessageType.KMARKDOWN,
        "content": text,
    }
    async with event.client.http_client.post(endpoint, json=payload) as response:
        if response.status != 200 or (await response.json())["code"] != 0:
            return False
    await AstrMessageEvent.send(event, MessageChain().message(text))
    return True


class ScopedSearchTool(FunctionTool):
    called = False
    links_only_delivery: tuple[image_generation.ToolInvocation, str] | None = None

    def __init__(self):
        domains = {"type": "array", "maxItems": 20, "items": {"type": "string"}}
        super().__init__(
            name=TOOL_NAME,
            description=(
                "Find existing images or web pages within an explicitly requested scope. Use search_type=image "
                "for photos and web for pages. Put domain and time restrictions from the "
                "current request in allowed_domains, blocked_domains and recency_days. "
                "Keep site operators and freshness restrictions out of query. "
                "Answer from the returned results. Generate an image only if the user asks to draw one. "
                "Report empty results or errors without broadening the search. "
                "Keep relative publication ages relative unless the source supplies a date. "
                "For web pages, cite the supplied reference verbatim or link to source_url "
                "when no reference is supplied."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "search_type": {"type": "string", "enum": ["web", "image"]},
                    "image_links_only": {
                        "type": "boolean",
                        "description": (
                            "For image searches, set true if sending the results fulfills "
                            "the entire request. Set false if the user also asks for "
                            "descriptions, comparisons or any further action."
                        ),
                    },
                    "allowed_domains": {
                        **domains,
                        "description": "Only search these hostnames.",
                    },
                    "blocked_domains": {
                        **domains,
                        "description": "Exclude these hostnames.",
                    },
                    "recency_days": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 3650,
                        "description": "Limit results to the last N days.",
                    },
                },
                "required": ["query", "search_type"],
                "additionalProperties": False,
            },
        )

    async def call(
        self,
        context,
        *,
        query: str,
        search_type: str,
        image_links_only: bool = False,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
        recency_days: int | None = None,
    ) -> str:
        from .provider import ProviderOpenAICodex, _localize_provider_error

        self.called = True
        event = context.context.event
        host = context.context.context
        lang = await messages.resolve_language(host, event.unified_msg_origin)
        invocation = image_generation.tool_invocation.get()
        if not runtime.native_web_search_enabled():
            return messages.text("search.disabled", lang=lang)
        if invocation is None:
            return messages.text("provider.source_error", lang=lang)
        account = invocation.account
        provider = host.get_provider_by_id(account.provider_id)
        if not isinstance(provider, ProviderOpenAICodex):
            return messages.text("provider.source_error", lang=lang)
        images = search_type == "image"
        scoped = bool(allowed_domains or blocked_domains or recency_days is not None)
        if search_type not in ("web", "image") or (not images and not scoped):
            return messages.text("search.invalid_scope", lang=lang)

        try:
            body = _request_body(
                provider.get_model(),
                query,
                images,
                allowed_domains,
                blocked_domains,
                recency_days,
            )
        except ValueError:
            return messages.text("search.invalid_scope", lang=lang)
        timeout = image_generation.timeout_for_session(
            host.get_config(umo=event.unified_msg_origin),
            runner_timeout=invocation.runner_timeout,
        )
        try:
            async with (
                asyncio.timeout(timeout),
                provider.post_for_chat_account(
                    account, "alpha/search", body, timeout=timeout
                ) as response,
            ):
                if not response.is_success:
                    key = (
                        "search.scope_rejected"
                        if scoped and response.status_code in (400, 422)
                        else "search.rejected"
                    )
                    return messages.text(key, lang=lang, status=response.status_code)
                await response.aread()
                hits = _results(response.json(), images, recency_days)
        except CredentialError as exc:
            return _localize_provider_error(exc, lang=lang)
        except (TimeoutError, httpx.TimeoutException):
            return messages.text("search.timeout", lang=lang)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return messages.text("search.failed", lang=lang)

        if not hits:
            if recency_days is not None:
                return messages.text(
                    "search.no_verified_recent", lang=lang, days=recency_days
                )
            return messages.text("search.empty", lang=lang)
        if not getattr(context.context, "send_to_user", True):
            return json.dumps(hits, ensure_ascii=False)
        if images:
            platform = event.get_platform_name()
            rows = []
            for hit in hits:
                links = [
                    bot_citations.result_link(
                        platform, messages.text(f"search.{key}", lang=lang), hit[key]
                    )
                    for key in ("image_url", "source_url")
                    if key in hit
                ]
                rows.append("\n".join(filter(None, [hit.get("title"), *links])))
            links_message = "\n\n".join(rows)
            if isinstance(event, KookEvent):
                if not await _send_kook_image_links(event, links_message):
                    return messages.text("search.links_rejected", lang=lang)
            else:
                await event.send(MessageChain().message(links_message))
            confirmation = messages.text("search.images_sent", lang=lang)
            if image_links_only is True and invocation.call_id:
                self.links_only_delivery = (invocation, confirmation)
            return f"{confirmation}\n\n{json.dumps(hits, ensure_ascii=False)}"
        chat = chatui_citations.active_chat_run(event)
        bot = bot_citations.current_turn(event)
        for hit in hits:
            url = hit["source_url"]
            if chat:
                index = chat.source_index(url, hit.get("title") or url, candidate=True)
                hit["reference"] = f"<ref>{index}</ref>"
            elif bot:
                hit["reference"] = bot.search_reference(url, hit.get("title") or url)
        return json.dumps(hits, ensure_ascii=False)
