"""Verify a connection-local Responses continuation without retaining chat history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


def digest(value: Any) -> bytes:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    ).digest()


def _replay(item: dict) -> dict | None:
    """Match only lossless representations emitted by the AstrBot history adapter."""
    kind = item.get("type")
    if item.get("status") not in (None, "completed"):
        return None
    clean = {k: v for k, v in item.items() if k not in ("id", "status")}
    if kind == "reasoning":
        if not clean.get("encrypted_content"):
            return None
        return clean
    if kind == "function_call":
        if not all(
            isinstance(clean.get(k), str) and clean[k]
            for k in ("name", "call_id", "arguments")
        ):
            return None
        return clean
    if kind != "message" or clean.get("role") != "assistant":
        return None
    if clean.pop("phase", None) not in (None, "final_answer"):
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
    # Mapping order within an item is immaterial. Serialized tool arguments and
    # encrypted reasoning must still match byte for byte.
    return hashlib.sha256(
        json.dumps(
            items, sort_keys=True, ensure_ascii=False, separators=(",", ":")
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
        return cls(response_id, _properties(body), _items(prefix), len(prefix))

    def extend(self, body: dict) -> dict:
        """Send only a nonempty extension of the exact previous request and reply."""
        items = body.get("input")
        if (
            not isinstance(items, list)
            or len(items) <= self.count
            or _properties(body) != self.properties
            or _items(items[: self.count]) != self.prefix
        ):
            return body
        return {
            **body,
            "previous_response_id": self.response_id,
            "input": items[self.count :],
        }
