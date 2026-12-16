"""What just happened, for the pages that are open. Nothing is kept: the audit log is the record.

There is one bus because there is one process. Without subscribers, as in the terminal chat and in
the tests, publishing does nothing.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager


class Bus:
    def __init__(self):
        self._subscribers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}

    def publish(self, event: dict) -> None:
        """Safe to call from any thread, as each conversation runs in its own."""
        for queue, loop in self._subscribers.copy().items():
            loop.call_soon_threadsafe(queue.put_nowait, event)

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue]:
        """Call it from the event loop. The queue gets every event published inside the block."""
        queue = asyncio.Queue()
        self._subscribers[queue] = asyncio.get_running_loop()
        try:
            yield queue
        finally:
            del self._subscribers[queue]


bus = Bus()
