import asyncio
from datetime import datetime, timezone
import threading
from typing import Any

STATUS_MESSAGES = {
    "PLACED": "has been placed",
    "ACCEPTED": "has been accepted by the restaurant",
    "PREPARING": "is now being prepared",
    "OUT_FOR_DELIVERY": "is out for delivery",
    "DELIVERED": "has been delivered",
    "CANCELLED": "has been cancelled",
}


class OrderEventBroker:
    """In-memory, thread-safe per-user pub/sub broker for order status SSE events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

    def subscribe(self, user_id: int) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.setdefault(user_id, set()).add(entry)
        return entry

    def unsubscribe(
        self,
        user_id: int,
        entry: tuple[asyncio.AbstractEventLoop, asyncio.Queue],
    ) -> None:
        with self._lock:
            entries = self._subscribers.get(user_id)
            if not entries:
                return
            entries.discard(entry)
            if not entries:
                self._subscribers.pop(user_id, None)

    def publish(self, user_id: int, event: dict[str, Any]) -> int:
        """Push an event strictly to subscribers belonging to `user_id`."""
        with self._lock:
            entries = list(self._subscribers.get(user_id, ()))
        delivered = 0
        for loop, queue in entries:
            if loop.is_closed():
                continue

            def _enqueue(q: asyncio.Queue = queue, payload: dict[str, Any] = event) -> None:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(payload)

            try:
                loop.call_soon_threadsafe(_enqueue)
                delivered += 1
            except RuntimeError:
                continue
        return delivered


order_event_broker = OrderEventBroker()


def build_order_status_event(
    *,
    order_id: int,
    restaurant_id: str,
    restaurant_name: str | None,
    previous_status: str,
    status: str,
) -> dict[str, Any]:
    label = restaurant_name or restaurant_id
    verb = STATUS_MESSAGES.get(status, f"updated to {status}")
    return {
        "type": "order_status",
        "order_id": order_id,
        "restaurant_id": restaurant_id,
        "restaurant_name": restaurant_name,
        "previous_status": previous_status,
        "status": status,
        "message": f"Order #{order_id} ({label}) {verb}.",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
