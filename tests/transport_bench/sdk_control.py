"""Change only the SDK event type for B/C/L, preserving H's HTTP and EOF policy."""

from __future__ import annotations

from functools import partial


def typed_events(provider):
    from openai.types.responses import ResponseStreamEvent

    from src.provider import _CodexSSEStream

    provider._create_sse = partial(
        type(provider)._create_sse, stream_cls=_CodexSSEStream[ResponseStreamEvent]
    )
