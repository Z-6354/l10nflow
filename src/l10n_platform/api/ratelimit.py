"""Small in-process fixed-window limiter for anonymous public traffic.

Single-node only: limits are per process, matching the SQLite control-plane scope.
"""

import threading
import time


class FixedWindowLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._state: dict[tuple[str, str], tuple[int, int]] = {}

    def allow(self, bucket: str, identity: str, limit: int, now=None) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = int(now if now is not None else time.time())
        window = now // 60
        key = (bucket, identity)
        with self._lock:
            if len(self._state) > 10000:
                self._state = {
                    existing: value for existing, value in self._state.items() if value[0] == window
                }
            start, count = self._state.get(key, (window, 0))
            if start != window:
                count = 0
            count += 1
            self._state[key] = (window, count)
        return count <= limit, max(0, (window + 1) * 60 - now)
