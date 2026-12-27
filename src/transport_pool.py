"""Lifetime management for account transports and their provider-local clients."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import Context
from typing import Any

_logger = logging.getLogger(__name__)
_UNSET = object()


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
    def __init__(self, fingerprint: object, transport: Any, tag: object = None) -> None:
        super().__init__(transport)
        self.fingerprint = fingerprint
        self.tag = tag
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
    """Manage shared and private transports in the same runtime.

    A source has one shared route. Providers borrow its transport through
    clients with separate cookie jars. Custom factories get private routes
    keyed by their owner, subject to the same invalidation and shutdown.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, object | None], _Route] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._orphan_closing: list[Any] = []
        self.closed = False

    def _drain_orphans(self, closing: list[Any]) -> None:
        if self._orphan_closing:
            closing.extend(self._orphan_closing)
            self._orphan_closing.clear()

    def _detach_owner(self, owner: object, closing: list[Any]) -> None:
        for key, route in list(self._entries.items()):
            if key[1] is owner:
                del self._entries[key]
                route.retire(closing)
                continue
            member = route.clients.pop(owner, None)
            if member is None:
                continue
            member.retire(closing)
            if not route.clients:
                del self._entries[key]
                route.retire(closing)

    def drop_owner(self, owner: object) -> None:
        """Synchronously detach an owner whose Provider was garbage-collected."""
        closing: list[Any] = []
        self._detach_owner(owner, closing)
        if not closing:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._orphan_closing.extend(closing)
            return
        if loop.is_closed():
            self._orphan_closing.extend(closing)
            return
        task = loop.create_task(_close_all(closing), context=Context())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard, context=Context())

    def generation(self, source_id: str) -> frozenset[_Route]:
        """Capture exactly the routes a pending refresh may invalidate."""
        return frozenset(
            v for (source, _), v in self._entries.items() if source == source_id
        )

    def binding(
        self, source_id: str, owner: object, fingerprint: object | None = None
    ) -> object | None:
        """Return the active per-provider lease identity for pre-send checks."""
        private = self._entries.get((source_id, owner))
        route = private or self._entries.get((source_id, None))
        if (
            not route
            or route.client.is_closed
            or (fingerprint is not None and route.fingerprint != fingerprint)
        ):
            return None
        if private is not None:
            return private
        member = route.clients.get(owner)
        if member is None or member.client.is_closed:
            return None
        return member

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
        tag: object = None,
    ):
        if self.closed:
            raise TransportRetired("The HTTP transport pool has been shut down.")
        if owner is None and borrow is not None:
            raise ValueError("A shared transport requires a provider owner.")
        key = (source_id, None if borrow is not None else owner)
        closing: list[Any] = []
        self._drain_orphans(closing)
        route = self._entries.get(key)
        if route is None or route.fingerprint != fingerprint or route.client.is_closed:
            replacement = _Route(fingerprint, create(), tag=tag)
            if route is not None:
                route.retire(closing)
            self._entries[key] = route = replacement

        # Reserve both resources before the first await. Another request can
        # rotate the source or release this provider while cleanup is pending.
        route.users += 1
        member = None
        try:
            if borrow is not None:
                current = route.clients.get(owner)
                if current is not None and current.client.is_closed:
                    del route.clients[owner]
                    current.retire(closing)
                    current = None
                if current is None:
                    current = _Resource(borrow(route.client))
                    route.clients[owner] = current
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
                if self._entries.get(key) is route:
                    del self._entries[key]
                route.retire(closing)
            route.release(closing)
            await self._close(closing)

    async def release(self, owner: object) -> None:
        """Detach only this provider, including all of its fallback sources."""
        closing: list[Any] = []
        self._drain_orphans(closing)
        self._detach_owner(owner, closing)
        await self._close(closing)

    async def invalidate(
        self,
        source_id: str,
        *,
        expected: frozenset[_Route] | None = None,
        keep_tag: object = _UNSET,
    ) -> None:
        closing: list[Any] = []
        self._drain_orphans(closing)
        for key, route in list(self._entries.items()):
            if key[0] != source_id:
                continue
            if expected is not None and route not in expected:
                continue
            if keep_tag is not _UNSET and route.tag == keep_tag:
                continue
            del self._entries[key]
            route.retire(closing)
        await self._close(closing)

    async def close(self) -> None:
        closing: list[Any] = []
        self._drain_orphans(closing)
        for route in self._entries.values():
            route.retire(closing)
        self._entries.clear()
        await self._close(closing)
        while self._closing:
            pending = tuple(self._closing)
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
            self._closing.difference_update(pending)

    async def shutdown(self) -> None:
        self.closed = True
        await self.close()
