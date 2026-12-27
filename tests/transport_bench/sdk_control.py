"""Change only the SDK event type for B/C/L, preserving H's HTTP and EOF policy."""

from __future__ import annotations

from functools import partial

# Version 1 stopped at [DONE]. Missing markers in old traces mean version 1.
SSE_CONTROL_VERSION = 2


def typed_events(provider):
    from openai.types.responses import ResponseStreamEvent

    from src.provider import _CodexSSEStream

    provider._create_sse = partial(
        type(provider)._create_sse, stream_cls=_CodexSSEStream[ResponseStreamEvent]
    )
