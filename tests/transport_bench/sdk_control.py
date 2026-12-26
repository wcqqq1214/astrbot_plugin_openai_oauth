"""B/C control path from the pool-only build, kept out of the runtime plugin."""

from __future__ import annotations


def typed_events(provider):
    async def create(client, body, headers):
        standard = set(provider.default_params) | {"stream", "store"}
        return await client.responses.create(
            **{k: v for k, v in body.items() if k in standard},
            extra_body={k: v for k, v in body.items() if k not in standard},
            **({"extra_headers": headers} if headers else {}),
        )

    provider._create_sse = create
