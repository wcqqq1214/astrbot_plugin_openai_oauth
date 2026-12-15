"""Carry native audio and runner-local video results through AstrBot's text adapter."""

from __future__ import annotations

import re
from uuid import uuid4

from . import oauth

_AUDIO_URL = re.compile(r"data:audio/([a-z0-9.+-]+);base64,", re.IGNORECASE)
_AUDIO_TYPES = {"mp3": "mpeg", "wave": "wav", "x-wav": "wav", "m4a": "mp4"}


def audio_url(part: dict) -> str | None:
    """Normalize inline Chat and Responses audio without fetching history URLs."""
    url = part.get("audio_url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(audio := part.get("input_audio"), dict):
        data = audio.get("data")
        if isinstance(data, str):
            url = (
                data
                if data.startswith("data:")
                else f"data:audio/{audio.get('format')};base64,{data}"
            )
    if not isinstance(url, str) or not (match := _AUDIO_URL.match(url)):
        return None
    fmt = match[1].lower()
    fmt = _AUDIO_TYPES.get(fmt, fmt)
    if fmt not in {"wav", "mpeg", "mp4", "ogg", "webm"} or len(url) == match.end():
        return None
    prefix = f"data:audio/{fmt};base64,"
    return url if url.startswith(prefix) else prefix + url[match.end() :]


def convert_messages(messages: list[dict], convert) -> list[dict]:
    """Preserve audio positions across the base converter's lossy audio handling."""
    audio = {}
    prepared = []
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and isinstance(content := message.get("content"), list)
        ):
            parts = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") in {"input_audio", "audio_url"}
                    and (url := audio_url(part))
                ):
                    key = uuid4().hex
                    audio[key] = url
                    part = {"type": "text", "text": key}
                parts.append(part)
            message = {**message, "content": parts}
        prepared.append(message)
    items = convert(prepared)
    if audio:
        for item in items:
            if item.get("role") == "user" and isinstance(item.get("content"), list):
                for part in item["content"]:
                    if part.get("type") == "input_text" and (
                        url := audio.get(part["text"])
                    ):
                        part.clear()
                        part.update(type="input_audio", audio_url=url)
    return items


def prepare_media(items: list[dict], model: str, config: dict, video) -> None:
    """Only expand attachment data in the outgoing request to a capable model."""
    if video is None and not any(
        isinstance(item.get("content"), list)
        and any(
            isinstance(part, dict) and part.get("type") == "input_audio"
            for part in item["content"]
        )
        for item in items
    ):
        return
    enabled = oauth.supports_audio(model, config)
    remaining = 48 * 1024 * 1024
    for item in reversed(items):
        if (
            item.get("type") == "function_call_output"
            and video
            and enabled
            and (
                not config.get("modalities")
                or {"tool_use", "image"}.issubset(config["modalities"])
            )
        ):
            output = item.get("output")
            if isinstance(output, str) and output in video.results:
                item["output"] = video.results[output]
        if item.get("role") != "user" or not isinstance(item.get("content"), list):
            continue
        for part in reversed(item["content"]):
            if part.get("type") != "input_audio":
                continue
            if not enabled or len(part["audio_url"]) > remaining:
                part.clear()
                part.update(
                    type="input_text",
                    text="[Audio]"
                    if not enabled
                    else "[Audio omitted: inline size limit]",
                )
            else:
                remaining -= len(part["audio_url"])
