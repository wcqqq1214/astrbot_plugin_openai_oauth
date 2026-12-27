"""Lifetime management for account transports and their provider-local clients."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import Context
from typing import Any

_logger = logging.getLogger(__name__)


class TransportRetired(RuntimeError):
    """A pending acquisition lost its owner before it could dispatch."""


class _Resource:
    """Remove from circulation immediately, close only after the final lease."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.users = 0
        self.retired = False

    def retire(self, closing: list[Any]) -> None:
        self.retired = True
        if not self.users:
            closing.append(self.client)

    def release(self, closing: list[Any]) -> None:
        self.users -= 1
        if self.retired and not self.users:
            closing.append(self.client)


class _Route(_Resource):
    def __init__(self, fingerprint: object, transport: Any) -> None:
        super().__init__(transport)
        self.fingerprint = fingerprint
        self.clients: dict[object, _Resource] = {}

    def retire(self, closing: list[Any]) -> None:
        for member in self.clients.values():
            member.retire(closing)
        self.clients.clear()
        super().retire(closing)


async def _close_all(clients: list[Any]) -> None:
    for client in clients:
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001 - cleanup must preserve the stream result
            _logger.warning("HTTP transport cleanup failed (%s)", type(exc).__name__)


class TransportPool:
    """One current route per account source in a single runtime.

    A shared route owns its network transport. Each provider borrows that
    transport through a separate client with its own cookie jar. A private
    route can also be used directly, without a borrowing client.
    """

    def __init__(self) -> None:
        self._entries: dict[str, _Route] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self.closed = False

    def generation(self, source_id: str) -> object | None:
        """An opaque handle, valid only while this exact route is current."""
        return self._entries.get(source_id)

    @property
    def clients(self) -> list[Any]:
        return [entry.client for entry in self._entries.values()]

    async def _close(self, clients: list[Any]) -> None:
        if clients:
            # A caller may be cancelled during credential rotation. Keep a
            # strong reference until cleanup actually finishes, without
            # retaining request context in the background task.
            task = asyncio.create_task(_close_all(clients), context=Context())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard, context=Context())
            await asyncio.shield(task)

    @asynccontextmanager
    async def lease(
        self,
        source_id: str,
        fingerprint: object,
        create: Callable[[], Any],
        *,
        owner: object | None = None,
        borrow: Callable[[Any], Any] | None = None,
    ):
        if self.closed:
            raise TransportRetired("The HTTP transport pool has been shut down.")
        if (owner is None) != (borrow is None):
            raise ValueError(
                "A shared transport requires both owner and client factory."
            )
        closing: list[Any] = []
        route = self._entries.get(source_id)
        if route is None or route.fingerprint != fingerprint or route.client.is_closed:
            replacement = _Route(fingerprint, create())
            if route is not None:
                route.retire(closing)
            self._entries[source_id] = route = replacement

        # Reserve both resources before the first await. Another request can
        # rotate the source or release this provider while cleanup is pending.
        route.users += 1
        member = None
        try:
            if borrow is not None:
                current = route.clients.get(owner)
                if current is None or current.client.is_closed:
                    replacement_client = _Resource(borrow(route.client))
                    if current is not None:
                        current.retire(closing)
                    route.clients[owner] = current = replacement_client
                member = current
                member.users += 1
            pending, closing = closing, []
            await self._close(pending)
            if route.retired or (member and member.retired):
                raise TransportRetired("The HTTP transport changed during acquisition.")
            yield member.client if member else route.client
        finally:
            if member is not None:
                member.release(closing)
            elif borrow is not None and not route.clients:
                # A failing client factory must not leave an ownerless route.
                del self._entries[source_id]
                route.retire(closing)
            route.release(closing)
            await self._close(closing)

    async def release(self, owner: object) -> None:
        """Detach only this provider, including all of its fallback sources."""
        closing: list[Any] = []
        for source_id, route in list(self._entries.items()):
            member = route.clients.pop(owner, None)
            if member is None:
                continue
            member.retire(closing)
            if not route.clients:
                del self._entries[source_id]
                route.retire(closing)
        await self._close(closing)

    async def invalidate(
        self, source_id: str, *, expected: object | None = None
    ) -> None:
        if expected is not None and expected is not self.generation(source_id):
            return
        closing: list[Any] = []
        if route := self._entries.pop(source_id, None):
            route.retire(closing)
        await self._close(closing)

    async def close(self) -> None:
        closing: list[Any] = []
        for route in self._entries.values():
            route.retire(closing)
        self._entries.clear()
        await self._close(closing)
        if self._closing:
            await asyncio.shield(asyncio.gather(*self._closing))

    async def shutdown(self) -> None:
        self.closed = True
        await self.close()
