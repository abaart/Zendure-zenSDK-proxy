"""
RequestQueue: coalesces concurrent GET requests and deduplicates POST requests.

GET coalescing
  Every GET that arrives while the worker is processing a previous batch
  receives the *same* response from a single device query, instead of
  triggering N separate upstream fetches.

POST deduplication
  If multiple POSTs with identical property key-sets are waiting, only the
  most recently received one is sent to the devices.  Earlier duplicates
  receive an immediate synthetic {"ack":"pong"} so HA is never blocked.
"""

from __future__ import annotations

import asyncio
from typing import Callable


# One property-key group returned by drain_posts().
# Each item: (payload, future_to_resolve, list_of_skipped_futures)
PostGroup = tuple[dict, asyncio.Future, list[asyncio.Future]]


class RequestQueue:
    def __init__(self):
        self._pending_gets: list[asyncio.Future] = []
        self._pending_posts: list[tuple[dict, asyncio.Future]] = []
        self._lock = asyncio.Lock()
        self._get_event = asyncio.Event()
        self._post_event = asyncio.Event()

    async def enqueue_get(self) -> asyncio.Future:
        """Add a GET request; return the Future the caller should await."""
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        async with self._lock:
            self._pending_gets.append(fut)
            self._get_event.set()
        return fut

    async def enqueue_post(self, payload: dict) -> asyncio.Future:
        """Add a POST request; return the Future the caller should await."""
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        async with self._lock:
            self._pending_posts.append((payload, fut))
            self._post_event.set()
        return fut

    async def drain_gets(self) -> list[asyncio.Future]:
        await self._get_event.wait()
        return await self.drain_gets_nowait()

    async def drain_gets_nowait(self) -> list[asyncio.Future]:
        async with self._lock:
            gets = _open_futures(self._pending_gets)
            self._pending_gets.clear()
            self._get_event.clear()
        return gets

    async def drain_posts(self, on_expired: Callable[[int], None] | None = None) -> list[PostGroup]:
        await self._post_event.wait()
        async with self._lock:
            posts = self._pending_posts
            self._pending_posts = []
            self._post_event.clear()
        expired = sum(fut.done() for _, fut in posts)
        if expired and on_expired is not None:
            on_expired(expired)
        return _dedup_posts(posts)

    def has_pending_posts(self) -> bool:
        return bool(self._pending_posts)

    async def cancel_pending(self) -> None:
        async with self._lock:
            for fut in self._pending_gets:
                fut.cancel()
            for _, fut in self._pending_posts:
                fut.cancel()
            self._pending_gets.clear()
            self._pending_posts.clear()
            self._get_event.clear()
            self._post_event.clear()

    async def depths(self) -> tuple[int, int]:
        """Return current incoming GET and POST queue depths."""
        async with self._lock:
            return len(self._pending_gets), len(self._pending_posts)


def _dedup_posts(posts: list[tuple[dict, asyncio.Future]]) -> list[PostGroup]:
    """
    Group POSTs by their property key-set.  Within each group keep only the
    last (most recently received) entry; the rest are "skipped".
    """
    groups: dict[frozenset, list[tuple[dict, asyncio.Future]]] = {}
    for payload, fut in posts:
        if fut.done():
            continue
        keys = frozenset((payload.get("properties") or {}).keys())
        group = groups.pop(keys, [])
        group.append((payload, fut))
        groups[keys] = group

    result: list[PostGroup] = []
    for group in groups.values():
        skipped = [fut for _, fut in group[:-1]]
        latest_payload, latest_fut = group[-1]
        result.append((latest_payload, latest_fut, skipped))
    return result


def _open_futures(futures: list[asyncio.Future]) -> list[asyncio.Future]:
    return [fut for fut in futures if not fut.done()]
