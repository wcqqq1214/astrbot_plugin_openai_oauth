"""Assemble AstrBot responses from the Codex backend's Responses stream."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable, Iterable
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import astrbot.core.message.components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.provider.entities import LLMResponse, TokenUsage
from openai.types.responses import Response

from . import bot_citations, chatui_citations, messages, oauth
from .oauth import StreamEventError

if TYPE_CHECKING:
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.provider.sources.chat_request import ChatAttempt


@dataclass(frozen=True)
class _ArgumentObserver:
    provider: CodexStreamMixin
    tool: FunctionTool
    on_delta: Callable[[object, str], bool | None]
    on_sources: Callable[[str, tuple[str, ...]], bool | None] | None = None


class _PublicText:
    """Remove opaque hosted citation handles from a view's plain text stream."""

    _open = "\ue200cite\ue202"

    def __init__(self) -> None:
        self.prefix = ""
        self.inside = False

    def feed(self, delta: str) -> str:
        """Pass prose through immediately, retaining at most a delimiter prefix."""
        text = self.prefix + delta
        self.prefix = ""
        if not self.inside and "\ue200" not in text:
            return text
        parts = []
        start = 0
        while start < len(text):
            if self.inside:
                end = text.find("\ue201", start)
                if end < 0:
                    break
                self.inside = False
                start = end + 1
                continue
            pos = text.find("\ue200", start)
            if pos < 0:
                parts.append(text[start:])
                break
            parts.append(text[start:pos])
            if text.startswith(self._open, pos):
                self.inside = True
                start = pos + len(self._open)
            elif len(text) - pos < len(self._open) and self._open.startswith(
                text[pos:]
            ):
                self.prefix = text[pos:]
                break
            else:
                parts.append(text[pos])
                start = pos + 1
        return "".join(parts)


class StreamInterrupted(RuntimeError):
    """Delivery is uncertain. Never retry an ambiguous send or partial response."""


class EmptyImageFollowupError(EmptyModelOutputError):
    """An image was delivered, but its requested text is still missing."""


def _hosted_call(item: Any) -> bool:
    # AstrBot runs local functions only after final delivery. Hosted tools can
    # already have executed when the first evidence arrives in a snapshot.
    kind = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
    return isinstance(kind, str) and kind != "function_call" and kind.endswith("_call")


def has_hosted_output(output: Any) -> bool:
    return isinstance(output, (list, tuple)) and any(_hosted_call(i) for i in output)


def _int_index(value: Any, default: int = 0) -> int:
    return value if type(value) is int else default


def _may_have_side_effects(kind: str, event: Any, field: Callable) -> bool:
    if kind in ("response.output_text.delta", "response.refusal.delta"):
        return bool(field(event, "delta"))
    if kind in ("response.output_item.added", "response.output_item.done"):
        return _hosted_call(field(event, "item"))
    return isinstance(kind, str) and "_call." in kind


class CodexStreamMixin:
    """Stream parsing for a Responses provider talking to the Codex backend.

    Codex can complete with an empty ``output`` list. In that case, collect the
    items from ``response.output_item.done`` events. The host class supplies
    ``_field`` and ``_parse_response``.
    """

    def with_tool_argument_observer(
        self,
        tools: ToolSet,
        tool: FunctionTool,
        on_delta: Callable[[object, str], bool | None],
        *,
        on_sources: Callable[[str, tuple[str, ...]], bool | None] | None = None,
    ) -> ToolSet:
        """Watch argument fragments for one tool on a request-local tool set.

        Args:
            tools: The host's authorized tool set for this request.
            tool: An active tool in that set. Replacing it invalidates the observer.
            on_delta: A nonblocking callback receiving an opaque per-attempt,
                per-call identity and untrusted JSON text. Return True to yield
                to scheduled work at a display boundary. Never execute a tool
                from these fragments. Only the host can authorize the final call.
            on_sources: Optional receipt for a single completed tool decision.
                Receives the call ID and public URLs cited or consulted by hosted search,
                not a claim-to-source map. Verify the call ID at execution.
                Return True if this view presents its own bibliography. The
                plain streaming footer is then omitted for that decision only.
                The completed response still carries the sources.

        Returns:
            A shallow copy preserving the original tool and permission checks.
        """
        scoped = copy(tools)
        scoped.tools = list(tools.tools)
        scoped._oauth_observers = {
            **getattr(tools, "_oauth_observers", {}),
            tool.name: _ArgumentObserver(self, tool, on_delta, on_sources),
        }
        return scoped

    def _source_observer(self, tools, name):
        observers = getattr(tools, "_oauth_observers", None)
        item = observers.get(name) if isinstance(observers, dict) else None
        if (
            isinstance(item, _ArgumentObserver)
            and item.provider is self
            and item.tool is tools.get_tool(name)
            and item.tool.active
        ):
            return item.on_sources
        return None

    @staticmethod
    def _response_with_output(
        response: Any, response_id: str | None, items: dict[int, Any]
    ) -> dict[str, Any]:
        """Rebuild a terminal response from the items delivered by its stream."""

        def field(name: str) -> Any:
            if isinstance(response, dict):
                return response.get(name)
            return getattr(response, name, None)

        assembled = {
            "id": field("id") or response_id,
            "status": field("status"),
            "incomplete_details": field("incomplete_details"),
            "usage": field("usage"),
            "output": [items[index] for index in sorted(items)],
        }
        if isinstance(response, dict):
            # Preserve the historical raw_completion mapping and its nested
            # SDK models even when the stream yielded plain JSON events.
            parsed = Response.model_construct(**assembled)
            return {key: getattr(parsed, key) for key in assembled}
        return assembled

    def _stream_failure(self, event: Any, response: Any) -> StreamEventError:
        """Preserve quota signals from either envelope without retaining output."""
        field = self._field
        error = field(event, "error") or field(response, "error") or event
        code = field(error, "code") or field(event, "code")
        if isinstance(error, str):
            code = code or error
        param = field(error, "param") or field(event, "param")
        status = (
            field(event, "status")
            or field(event, "status_code")
            or field(error, "status")
            or field(error, "status_code")
        )
        return StreamEventError(
            "Responses API stream failed.",
            code=code,
            param=param,
            status_code=status
            if isinstance(status, int) and 400 <= status < 600
            else None,
            body={
                "error": {
                    "code": code,
                    "param": param,
                    "type": field(error, "type"),
                    "message": field(error, "message", ""),
                }
            },
        )

    async def _consume_stream(
        self,
        stream: Any,
        tools: Any,
        *,
        replay_origin: str | None = None,
        bot: bot_citations.BotCitations | None = None,
        image_only_completion: bool | None = None,
        reply_language: str | None = None,
        attempt: ChatAttempt | None = None,
        on_exposed: Callable[[], None] | None = None,
        on_rate_limits: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        """Keep partial response state scoped to a single stream attempt."""
        response_id: str | None = None
        usage: TokenUsage | None = None
        text_parts: list[str] = []
        # Deltas are fragments of one text; a new item or summary part starts
        # a new segment, matching how complete responses separate them.
        reasoning_parts: list[list[str]] = []
        reasoning_segment: tuple[Any, Any, Any] | None = None
        function_calls: list[dict] = []
        function_calls_by_id: dict[str, dict] = {}
        duplicate_call_ids: set[str] = set()
        observers = getattr(tools, "_oauth_observers", None)
        watching: dict[str, tuple[object, _ArgumentObserver]] = {}
        output_items: dict[int, Any] = {}
        citations: dict[str, str] = {}

        chat_texts = chatui_citations.begin_response()
        # Native ChatUI and bot citations rely on the original annotation offsets.
        # Only handle the plain-text fallback for a scoped source consumer.
        public = (
            _PublicText()
            if chat_texts is None
            and bot is None
            and isinstance(observers, dict)
            and any(self._source_observer(tools, name) for name in observers)
            else None
        )
        texts = (
            defaultdict(chatui_citations.CitationText)
            if bot is not None
            else chat_texts
        )

        def collect_parts(
            parts: Iterable[Any], output_index: int, first_index: int = 0
        ) -> None:
            for part_index, part in enumerate(parts, first_index):
                kind = self._field(part, "type")
                if kind not in {"output_text", "refusal"}:
                    continue
                content = texts[output_index, part_index] if texts is not None else None
                if content is not None:
                    content.text = self._field(
                        part, "text" if kind == "output_text" else "refusal", ""
                    )
                self._collect_url_citations(
                    self._field(part, "annotations", []) or [],
                    citations,
                    content,
                    bot=bot,
                )

        async for event in stream:
            event_type = self._field(event, "type", "")
            # Hosted tools can run without emitting a text chunk.
            if on_exposed is not None and _may_have_side_effects(
                event_type, event, self._field
            ):
                on_exposed()
            event_response = self._field(event, "response")
            if event_response is not None:
                if on_exposed is not None and has_hosted_output(
                    self._field(event_response, "output")
                ):
                    on_exposed()
                response_id = self._field(event_response, "id", response_id)
                snapshot = self._extract_response_usage(event_response)
                if snapshot is not None:
                    usage = snapshot
                    if attempt is not None:
                        attempt.usage = snapshot

            if event_type == "codex.rate_limits":
                if on_rate_limits is not None:
                    windows = oauth.parse_rate_limit_event(event)
                    if windows:
                        on_rate_limits(windows)
                continue

            if event_type == "error":
                raise self._stream_failure(event, event_response)

            if event_type in {"response.output_text.delta", "response.refusal.delta"}:
                delta = self._field(event, "delta", "")
                if delta:
                    text_delta = str(delta)
                    if attempt is not None:
                        attempt.mark_first_token()
                    if texts is not None:
                        key = (
                            _int_index(self._field(event, "output_index", 0)),
                            _int_index(self._field(event, "content_index", 0)),
                        )
                        texts[key].append(text_delta)
                    text_parts.append(text_delta)
                    if bot is not None:
                        continue
                    if public is not None:
                        text_delta = public.feed(text_delta)
                        if not text_delta:
                            continue
                    yield LLMResponse(
                        "assistant",
                        result_chain=MessageChain(chain=[Comp.Plain(text_delta)]),
                        is_chunk=True,
                        id=response_id,
                    )
                continue

            if event_type in {
                "response.reasoning_text.delta",
                "response.reasoning_summary_text.delta",
            }:
                delta = self._field(event, "delta", "")
                if delta:
                    reasoning_delta = str(delta)
                    if attempt is not None:
                        attempt.mark_first_token()
                    segment = (
                        self._field(event, "item_id"),
                        self._field(event, "summary_index"),
                        self._field(event, "content_index"),
                    )
                    if not reasoning_parts or segment != reasoning_segment:
                        reasoning_parts.append([])
                        reasoning_segment = segment
                    reasoning_parts[-1].append(reasoning_delta)
                    yield LLMResponse(
                        "assistant",
                        reasoning_content=reasoning_delta,
                        is_chunk=True,
                        id=response_id,
                    )
                continue

            if event_type == "response.output_text.annotation.added":
                key = (
                    _int_index(self._field(event, "output_index", 0)),
                    _int_index(self._field(event, "content_index", 0)),
                )
                self._collect_url_citations(
                    [self._field(event, "annotation")],
                    citations,
                    texts[key] if texts is not None else None,
                    bot=bot,
                )
                continue

            if event_type == "response.content_part.done":
                collect_parts(
                    [self._field(event, "part")],
                    _int_index(self._field(event, "output_index", 0)),
                    _int_index(self._field(event, "content_index", 0)),
                )
                continue

            if event_type == "response.output_item.done":
                item = self._field(event, "item")
                if item is not None:
                    if watching and isinstance(item_id := self._field(item, "id"), str):
                        watching.pop(item_id, None)
                    index = self._field(event, "output_index")
                    if isinstance(index, bool) or not isinstance(index, int):
                        index = max(output_items, default=-1) + 1
                    output_items[index] = item
                    collect_parts(self._field(item, "content", []) or [], index)
                continue

            if event_type == "response.output_item.added":
                item = self._field(event, "item")
                if self._field(item, "type") == "function_call":
                    arguments = self._field(item, "arguments", "")
                    if isinstance(arguments, dict):
                        arguments = json.dumps(arguments, ensure_ascii=False)
                    initial_args = str(arguments or "")
                    call = {
                        "item_id": self._field(item, "id"),
                        "call_id": str(self._field(item, "call_id", "") or ""),
                        "name": str(self._field(item, "name", "") or ""),
                        "arguments": [initial_args] if initial_args else [],
                    }
                    function_calls.append(call)
                    item_id = call["item_id"]
                    if isinstance(item_id, str) and item_id:
                        if item_id in function_calls_by_id:
                            duplicate_call_ids.add(item_id)
                        else:
                            function_calls_by_id[item_id] = call
                    if (
                        isinstance(observers, dict)
                        and isinstance(item_id, str)
                        and item_id
                    ):
                        observer = observers.get(call["name"])
                        if (
                            isinstance(observer, _ArgumentObserver)
                            and observer.provider is self
                            and observer.tool is tools.get_tool(call["name"])
                            and observer.tool.active
                            and not call["arguments"]
                            and item_id not in duplicate_call_ids
                        ):
                            watching[item_id] = (object(), observer)
                        else:
                            watching.pop(item_id, None)
                continue

            if event_type == "response.function_call_arguments.done":
                if watching and isinstance(
                    item_id := self._field(event, "item_id"), str
                ):
                    watching.pop(item_id, None)
                continue

            if event_type == "response.function_call_arguments.delta":
                # Parallel calls stream their arguments by item ID.
                item_id = self._field(event, "item_id")
                call = (
                    function_calls_by_id.get(item_id)
                    if isinstance(item_id, str) and item_id
                    else None
                )
                if call is None and item_id:
                    call = next(
                        (c for c in function_calls if c["item_id"] == item_id), None
                    )
                if call is None and function_calls:
                    call = function_calls[-1]
                if call is not None:
                    delta = str(self._field(event, "delta", "") or "")
                    if delta:
                        call["arguments"].append(delta)
                    if watching and (
                        not isinstance(item_id, str) or call["item_id"] != item_id
                    ):
                        # A best-effort fallback used by final assembly cannot
                        # safely attribute fragments to a live observer.
                        watching.clear()
                    if watching and item_id in watching and delta:
                        token, observer = watching[item_id]
                        if (
                            observer.tool is not tools.get_tool(call["name"])
                            or not observer.tool.active
                        ):
                            watching.pop(item_id)
                            continue
                        # A callback can publish a fragment even if it raises.
                        # Unobserved arguments stay private to this attempt.
                        if on_exposed is not None:
                            on_exposed()
                        try:
                            if observer.on_delta(token, delta) is True:
                                # The SDK can drain many buffered events without
                                # yielding to a preview task. No timer or I/O wait.
                                await asyncio.sleep(0)
                        except Exception:  # noqa: BLE001 - isolate plugin observers
                            # A preview failure must never retry a model request
                            # or put potentially sensitive arguments in logs.
                            watching.pop(item_id, None)
                continue

            if event_type in {
                "response.completed",
                "response.incomplete",
                "response.failed",
            }:
                if (
                    event_type == "response.failed"
                    or self._field(event_response, "status") == "failed"
                ):
                    raise self._stream_failure(event, event_response)
                final: LLMResponse | None = None
                if event_response is not None:
                    if (
                        self._field(
                            self._field(event_response, "incomplete_details"),
                            "reason",
                        )
                        == "content_filter"
                    ):
                        raise RuntimeError(
                            "Responses API output was rejected by the provider "
                            f"content filter. response_id={response_id}"
                        )
                    completed_output = self._field(event_response, "output")
                    parse_options = (
                        {"replay_origin": replay_origin}
                        if replay_origin is not None
                        else {}
                    )
                    if completed_output:
                        # AstrBot exposes this object on LLMResponse.raw_completion.
                        # Construct the SDK model only once, at the terminal event.
                        if isinstance(event_response, dict):
                            event_response = Response.model_construct(**event_response)
                        try:
                            final = await self._parse_response(
                                event_response, tools, **parse_options
                            )
                        except EmptyModelOutputError:
                            if (
                                image_only_completion is None
                                or event_type != "response.completed"
                            ):
                                raise
                        for index, item in enumerate(completed_output):
                            collect_parts(self._field(item, "content", []) or [], index)
                    elif output_items:
                        try:
                            final = await self._parse_response(
                                self._response_with_output(
                                    event_response, response_id, output_items
                                ),
                                tools,
                                **parse_options,
                            )
                        except EmptyModelOutputError:
                            final = None
                if final is None:
                    final = self._assemble_streamed_response(
                        response_id,
                        text_parts,
                        ["".join(part) for part in reasoning_parts],
                        function_calls,
                        usage=usage,
                    )
                else:
                    # The base parser sees only the terminal event.
                    final.usage = usage
                # Earlier tool rounds may still need a source overview.
                turn = bot or bot_citations.current_turn()
                if (
                    image_only_completion is not None
                    and event_type == "response.completed"
                    and (final is None or not final.tools_call_name)
                    and not (final and (final.completion_text or "").strip())
                ):
                    if not image_only_completion:
                        raise EmptyImageFollowupError(
                            f"Image follow-up returned no text. response_id={response_id}"
                        )
                    confirmation = MessageChain().message(
                        messages.text("image.sent", lang=reply_language)
                    )
                    if final is None:
                        final = LLMResponse("assistant", id=response_id, usage=usage)
                    final.result_chain = confirmation
                    if turn is None:
                        yield LLMResponse(
                            "assistant",
                            result_chain=confirmation,
                            is_chunk=True,
                            id=response_id,
                        )
                if final is None:
                    raise EmptyModelOutputError(
                        f"Responses stream returned no usable output. "
                        f"response_id={response_id}"
                    )
                suffix = None
                if turn is not None:
                    raw_text = final.completion_text or ""
                    body = turn.render(
                        raw_text,
                        texts or {},
                        citations,
                        reply_language,
                        final_answer=not final.tools_call_name,
                    )
                    if body != raw_text:
                        final.completion_text = body
                    chunk = (
                        body[len(raw_text) :] if bot is None and text_parts else body
                    )
                    if chunk:
                        yield LLMResponse(
                            "assistant",
                            result_chain=MessageChain().message(chunk),
                            is_chunk=True,
                            id=final.id or response_id,
                        )
                elif chat_texts is None and event_response is not None:
                    if public is not None and "\ue200" in (final.completion_text or ""):
                        # Keep the original provider object intact for replay.
                        final.completion_text = _PublicText().feed(
                            final.completion_text
                        )
                    suffix = self._append_citations(
                        final, citations, reply_language=reply_language
                    )
                if (
                    observers
                    and event_type == "response.completed"
                    and event_response is not None
                    and len(final.tools_call_name) == len(final.tools_call_ids) == 1
                    and final.tools_call_ids[0]
                    and (
                        receive := self._source_observer(
                            tools, final.tools_call_name[0]
                        )
                    )
                ):
                    # The host records only prose and function arguments for a
                    # tool decision. Never forward raw completions or queries.
                    items = (
                        self._field(event_response, "output") or output_items.values()
                    )
                    urls = self._search_urls(items, citations)
                    if urls:
                        try:
                            if receive(final.tools_call_ids[0], urls) is True:
                                suffix = None
                        except Exception as exc:  # noqa: BLE001 - isolate plugin observers
                            logger.debug(
                                "Source observer failed (%s)", type(exc).__name__
                            )
                if suffix and text_parts:
                    yield LLMResponse(
                        "assistant",
                        result_chain=MessageChain().message(suffix),
                        is_chunk=True,
                        id=final.id or response_id,
                    )
                yield final
                return

        raise StreamInterrupted(
            f"Responses stream ended without a terminal event. response_id={response_id}"
        )

    def _search_urls(
        self, items: Iterable[Any], citations: Iterable[str]
    ) -> tuple[str, ...]:
        """Keep bounded page URLs, separate from the model's output and query."""
        urls: dict[str, None] = {}

        def add_url(url: Any) -> None:
            if (
                len(urls) >= 64
                or not isinstance(url, str)
                or not url.startswith(("https://", "http://"))
                or len(url) > 1200
                or any(c.isspace() or ord(c) < 32 or c in "<>\\" for c in url)
            ):
                return
            try:
                address = urlsplit(url)
            except ValueError:
                return
            if address.hostname and address.username is None:
                urls[url] = None

        # Annotation URLs can include tracking parameters absent
        # from action.sources. Preserve both exact strings.
        for url in citations:
            add_url(url)
        for item in items:
            if self._field(item, "type") != "web_search_call" or self._field(
                item, "status"
            ) not in (
                "completed",
                None,
            ):
                continue
            action = self._field(item, "action")
            sources = self._field(action, "sources") or ()
            if not isinstance(sources, (list, tuple)):
                continue
            for source in sources:
                if self._field(source, "type") == "url":
                    add_url(self._field(source, "url"))
        return tuple(urls)

    def _collect_url_citations(
        self,
        annotations: Iterable[Any],
        citations: dict[str, str],
        content: chatui_citations.CitationText | None,
        *,
        bot: bot_citations.BotCitations | None,
    ) -> None:
        positions = []
        for annotation in annotations:
            if self._field(annotation, "type") != "url_citation":
                continue
            raw_url = self._field(annotation, "url")
            if not isinstance(raw_url, str):
                continue
            url = raw_url.strip()
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
            raw_title = self._field(annotation, "title")
            title = raw_title.strip() if isinstance(raw_title, str) else ""
            title = citations.setdefault(url, title or url)
            if content is not None:
                start = self._field(annotation, "start_index")
                end = self._field(annotation, "end_index")
                positioned = (
                    isinstance(start, int)
                    and isinstance(end, int)
                    and 0 <= start <= end
                    and end > 0
                )
                if bot is not None:
                    if positioned:
                        content.marks[end, url] = None
                else:
                    positions.append((url, title, end if positioned else None))
        if content is not None and positions:
            chatui_citations.publish(content, positions)

    @staticmethod
    def _append_citations(
        response: LLMResponse,
        citations: dict[str, str],
        *,
        reply_language: str | None = None,
    ) -> str | None:
        """Append a deduplicated sources block once to a final response."""
        if not citations:
            return None
        lines = [
            f"{number}. [{title}]({url})"
            for number, (url, title) in enumerate(citations.items(), start=1)
        ]
        sources_block = (
            messages.text("search.sources", lang=reply_language)
            + "\n"
            + "\n".join(lines)
        )
        existing = response.completion_text or ""
        if not existing or existing.endswith("\n\n"):
            suffix = sources_block
        elif existing.endswith("\n"):
            suffix = f"\n{sources_block}"
        else:
            suffix = f"\n\n{sources_block}"
        response.result_chain = MessageChain().message(existing + suffix)
        return suffix

    def _assemble_streamed_response(
        self,
        response_id: str | None,
        text_parts: list[str],
        reasoning_parts: list[str],
        function_calls: list[dict],
        usage: TokenUsage | None = None,
    ) -> LLMResponse | None:
        """Build a final LLMResponse from streamed deltas like ``_parse_response``."""
        llm_response = LLMResponse("assistant", id=response_id, usage=usage)
        completion_text = "".join(text_parts)
        if completion_text:
            llm_response.result_chain = MessageChain().message(completion_text)
        if reasoning_parts:
            llm_response.reasoning_content = "\n".join(reasoning_parts)
        for call in function_calls:
            arguments = call["arguments"]
            if isinstance(arguments, list):
                arguments = "".join(arguments)
            if isinstance(arguments, str):
                try:
                    parsed = json.loads(arguments)
                except json.JSONDecodeError:
                    parsed = {}
            elif arguments is None:
                parsed = {}
            else:
                parsed = arguments
            llm_response.tools_call_args.append(parsed)
            llm_response.tools_call_name.append(call["name"])
            llm_response.tools_call_ids.append(call["call_id"])
        if llm_response.tools_call_args:
            llm_response.role = "tool"
        has_text = bool((llm_response.completion_text or "").strip())
        has_reasoning = bool((llm_response.reasoning_content or "").strip())
        if not has_text and not has_reasoning and not llm_response.tools_call_args:
            return None
        return llm_response

    def _extract_response_usage(self, response: Any) -> TokenUsage | None:
        """Extract usage from a terminal Responses event.

        Codex may send the completed response with an empty ``output`` list while
        the actual text arrived through delta events. In that case the base
        Responses parser is intentionally skipped, so preserve the usage here.
        """
        usage = self._field(response, "usage")
        if usage is None:
            return None

        input_tokens = self._field(usage, "input_tokens")
        output_tokens = self._field(usage, "output_tokens")
        input_details = self._field(usage, "input_tokens_details")
        cached_tokens = self._field(input_details, "cached_tokens")
        if input_tokens is None and output_tokens is None and cached_tokens is None:
            return None
        cached_tokens = cached_tokens or 0
        return TokenUsage(
            input_other=max((input_tokens or 0) - cached_tokens, 0),
            input_cached=cached_tokens,
            output=output_tokens or 0,
        )
