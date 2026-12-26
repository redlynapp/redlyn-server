"""A small in-memory sliding-window rate limiter.

The server runs as a single process, so memory is the right place for this. If it ever runs as
several workers, each worker keeps its own counts, which still caps abuse at N x the limit.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .errors import ApiError


@dataclass(frozen=True)
class Limit:
    name: str
    max_hits: int
    window_seconds: float


class RateLimiter:
    _PRUNE_EVERY = 1000

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[tuple[Limit, str], deque[float]] = {}
        self._lock = Lock()
        self._calls = 0

    def hit(self, limit: Limit, key: str) -> None:
        """Count one hit for key, or raise 429 if its window is already full."""
        with self._lock:
            hits = self._window(limit, key)
            self._raise_if_full(limit, hits)
            hits.append(self._clock())

    def check(self, limit: Limit, key: str) -> None:
        """Raise 429 if key is full, without counting a hit. Pair with add() to count failures."""
        with self._lock:
            self._raise_if_full(limit, self._window(limit, key))

    def add(self, limit: Limit, key: str) -> None:
        """Count a hit without checking."""
        with self._lock:
            self._window(limit, key).append(self._clock())

    def _window(self, limit: Limit, key: str) -> deque[float]:
        now = self._clock()
        self._maybe_prune(now)
        hits = self._hits.setdefault((limit, key), deque())
        while hits and hits[0] <= now - limit.window_seconds:
            hits.popleft()
        return hits

    def _raise_if_full(self, limit: Limit, hits: deque[float]) -> None:
        if len(hits) < limit.max_hits:
            return
        seconds = max(1, math.ceil(hits[0] + limit.window_seconds - self._clock()))
        raise ApiError(
            429,
            "rate_limited",
            f"Too many attempts. Try again in {seconds} seconds.",
            headers={"Retry-After": str(seconds)},
        )

    def _maybe_prune(self, now: float) -> None:
        # Drop idle keys now and then so memory can't grow without bound.
        self._calls += 1
        if self._calls % self._PRUNE_EVERY:
            return
        stale = [
            key
            for key, hits in self._hits.items()
            if not hits or hits[-1] <= now - key[0].window_seconds
        ]
        for key in stale:
            del self._hits[key]
