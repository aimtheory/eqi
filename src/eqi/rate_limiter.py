from __future__ import annotations

import threading
import time


class TokenBucketRateLimiter:
    """A small in-process rate limiter for SEC fair-access (10 rps/IP).

    This is a best-effort limiter within a single EQI process. It is not a
    distributed/global limiter across multiple replicas.
    """

    def __init__(self, rate_per_sec: float, capacity: float | None = None) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be > 0")
        self._rate_per_sec = float(rate_per_sec)
        self._capacity = float(capacity if capacity is not None else rate_per_sec)
        self._tokens = self._capacity
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> None:
        if tokens <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_refill
                if elapsed > 0:
                    self._tokens = min(self._capacity, self._tokens + elapsed * self._rate_per_sec)
                    self._last_refill = now

                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return

                deficit = tokens - self._tokens
                sleep_for = max(deficit / self._rate_per_sec, 0.0)

            # Sleep outside the lock so concurrent callers can make progress.
            time.sleep(min(sleep_for, 1.0))

