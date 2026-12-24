"""In-process publish/subscribe for Server-Sent Events."""

from __future__ import annotations

import asyncio
from typing import Any

Event = tuple[str, Any]
CLOSED = "closed"  # the last event a subscriber gets: dl-ui is shutting down


class EventBus:
    def __init__(self, queue_size: int = 1000) -> None:
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self._queue_size = queue_size
        self.closed = False

    @property
    def listening(self) -> bool:
        """Whether any page is open: subscribed to the events."""
        return bool(self._subscribers)

    def subscribe(self) -> asyncio.Queue[Event]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Event]) -> None:
        self._subscribers.discard(queue)

    def close(self) -> None:
        """End every subscriber's stream, and any later one's at once: open streams would
        keep the server from shutting down until its timeout."""
        self.closed = True
        self.publish(CLOSED, {})

    def publish(self, event: str, data: Any) -> None:
        """To every subscriber; nothing more once closed, but CLOSED (it's their last)."""
        if self.closed and event != CLOSED:
            return
        for queue in list(self._subscribers):
            try:
                queue.put_nowait((event, data))
            except asyncio.QueueFull:
                # A stalled client: drop its backlog and tell it to reload state (or, closing,
                # that it's over: else it would wait on, and the server with it).
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait((CLOSED, {}) if event == CLOSED else ("resync", {}))
