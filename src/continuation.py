"""Verify a connection-local Responses continuation without retaining chat history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

_CALL_ID_LIMIT = 64


def digest(value: Any) -> bytes:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).digest()


def _exact_number(token: str) -> float | int:
    # Reject any representation that would change during the JSON round trip.
    value = float(token) if any(c in token for c in ".eE") else int(token)
    if json.dumps(value, allow_nan=False) != token:
        raise ValueError("Lossy JSON number")
    return value


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON object key")
        obj[key] = value
    return obj


def _reject_constant(value: str) -> Any:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _canonical_tool_arguments(raw: str) -> str:
    """Normalize valid duplicate-free JSON object arguments to compact form.

    Preserves exact key order and int-vs-float distinction while rejecting
    duplicate keys and non-finite numbers so AstrBot's dict round-trip matches
    only when the replayed arguments are strictly equivalent.
    """
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_constant,
            parse_float=_exact_number,
            parse_int=_exact_number,
        )
    except (ValueError, RecursionError):
        return raw
    if not isinstance(parsed, dict):
        return raw
    return json.dumps(
        parsed,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _normalize_input_item(item: Any) -> Any:
    if (
        isinstance(item, dict)
        and item.get("type") == "function_call"
        and isinstance(item.get("arguments"), str)
    ):
        canonical = _canonical_tool_arguments(item["arguments"])
        if canonical != item["arguments"]:
            return {**item, "arguments": canonical}
    return item


def _replay(item: dict) -> dict | None:
    """Match only lossless representations emitted by the AstrBot history adapter."""
    kind = item.get("type")
    if item.get("status") not in (None, "completed"):
        return None
    clean = {k: v for k, v in item.items() if k not in ("id", "status")}
    if kind == "reasoning":
        clean = {k: v for k, v in clean.items() if v is not None}
        if not clean.get("encrypted_content"):
            return None
        return clean
    if kind == "function_call":
        clean = {k: v for k, v in clean.items() if v is not None}
        if set(clean) != {"type", "name", "call_id", "arguments"}:
            return None
        if not all(
            isinstance(clean.get(k), str) and clean[k]
            for k in ("name", "call_id", "arguments")
        ):
            return None
        if len(clean["call_id"]) > _CALL_ID_LIMIT:
            return None
        clean["arguments"] = _canonical_tool_arguments(clean["arguments"])
        return clean
    if kind != "message" or clean.get("role") != "assistant":
        return None
    if clean.pop("phase", None) not in (None, "final_answer"):
        return None
    clean = {k: v for k, v in clean.items() if v is not None}
    if set(clean) - {"type", "role", "content"}:
        return None
    parts = clean.get("content")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        return None
    part = parts[0]
    if (
        part.get("type") != "output_text"
        or not isinstance(part.get("text"), str)
        or part.get("annotations")
        or part.get("logprobs")
        or set(part) - {"type", "text", "logprobs", "annotations"}
    ):
        return None
    clean["content"] = part["text"]
    return clean


def _properties(body: dict) -> bytes:
    return digest({k: v for k, v in body.items() if k != "input"})


def _items(items: list) -> bytes:
    # Mapping order within an item is immaterial. Tool arguments only match
    # across strict JSON object formatting equivalence (exact key order and types).
    normalized = [_normalize_input_item(item) for item in items]
    return hashlib.sha256(
        json.dumps(
            normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).digest()


@dataclass(frozen=True, repr=False)
class Continuation:
    response_id: str
    properties: bytes
    prefix: bytes
    count: int

    @classmethod
    def completed(cls, body: dict, response: dict) -> Continuation | None:
        """Only the full, successful terminal output can anchor a continuation."""
        items = body.get("input")
        output = response.get("output")
        response_id = response.get("id")
        if (
            not isinstance(items, list)
            or not items
            or not isinstance(output, list)
            or not output
            or not isinstance(response_id, str)
            or not response_id
            or response.get("status") != "completed"
            or response.get("model") != body.get("model")
            or response.get("incomplete_details")
            or response.get("error")
        ):
            return None
        prefix = list(items)
        for item in output:
            if not isinstance(item, dict) or (replay := _replay(item)) is None:
                return None
            prefix.append(replay)
        try:
            response_id.encode()
            return cls(response_id, _properties(body), _items(prefix), len(prefix))
        except (ValueError, TypeError, RecursionError, OverflowError):
            # Continuation is optional. Never lose a completed response.
            return None

    def extend(self, body: dict) -> dict:
        """Send only a nonempty extension of the exact previous request and reply."""
        items = body.get("input")
        if not isinstance(items, list) or len(items) <= self.count:
            return body
        try:
            if (
                _properties(body) != self.properties
                or _items(items[: self.count]) != self.prefix
            ):
                return body
        except (ValueError, TypeError, RecursionError, OverflowError):
            return body
        return {
            **body,
            "previous_response_id": self.response_id,
            "input": items[self.count :],
        }
