"""Small in-process fixed-window limiter for anonymous public traffic.

Single-node only: limits are per process, matching the SQLite control-plane scope.
"""

import threading
import time


class FixedWindowLimiter:
    def __init__(self, max_entries: int, *, window_seconds: int):
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._state: dict[tuple[str, str], tuple[int, int]] = {}
        self._window: int | None = None
        self.max_entries = max_entries

    def allow(self, bucket: str, identity: str, limit: int, now=None) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = int(now if now is not None else time.time())
        window = now // self.window_seconds
        key = (bucket, identity)
        with self._lock:
            if self._window != window:
                self._state = {}
                self._window = window
            start, count = self._state.get(key, (window, 0))
            if start != window:
                count = 0
            count += 1
            self._state[key] = (window, count)
            while len(self._state) > self.max_entries:
                oldest = next(iter(self._state))
                self._state.pop(oldest)
                if oldest == key:
                    # Keep the current identity even if it was the oldest entry.
                    self._state[key] = (window, count)
        return count <= limit, max(0, (window + 1) * self.window_seconds - now)
