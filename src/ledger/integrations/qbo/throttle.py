"""Client-side request pacing per QuickBooks company (realm).

Intuit throttles at 10 requests per second per realm and app and 500 per minute per realm, and
answers excess with HTTP 429. Pacing below those limits on our side keeps a full sync from
spending its retry budget on 429s.

Each ``acquire`` reserves a send slot under a lock and sleeps outside it. Reservations are kept
in non-decreasing order, so callers on several threads are served first come, first served, and
for every configured window (n, w) no half-open interval of length w contains more than n slots.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Final

QBO_WINDOWS: Final[tuple[tuple[int, float], ...]] = ((10, 1.0), (500, 60.0))


class SlidingWindowLimiter:
    def __init__(
        self,
        windows: Sequence[tuple[int, float]] = QBO_WINDOWS,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not windows or any(n < 1 or w <= 0 for n, w in windows):
            raise ValueError("windows must be non-empty (count >= 1, seconds > 0)")
        self._windows = tuple(windows)
        self._horizon = max(w for _, w in windows)
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._slots: dict[str, deque[float]] = {}

    def reserve(self, key: str) -> float:
        """Reserve the earliest permissible slot for ``key``; returns seconds to wait."""
        with self._lock:
            now = self._monotonic()
            slots = self._slots.setdefault(key, deque())
            while slots and slots[0] <= now - self._horizon:
                slots.popleft()
            at = max(now, slots[-1]) if slots else now
            changed = True
            while changed:
                changed = False
                for count, width in self._windows:
                    # Slots in (at - width, at]; all reservations are <= at. The candidate must
                    # move ``at`` forward: with binary floats ``s + w - w`` can differ from ``s``,
                    # and comparing only the window bound could then loop forever.
                    if len(slots) >= count and slots[-count] > at - width:
                        candidate = slots[-count] + width
                        if candidate > at:
                            at = candidate
                            changed = True
            slots.append(at)
            return at - now

    def acquire(self, key: str) -> None:
        delay = self.reserve(key)
        if delay > 0:
            self._sleep(delay)
