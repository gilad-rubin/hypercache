from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest


class Clock:
    """The time every cache reads: it stands still until a test advances it."""

    def __init__(self) -> None:
        self.seconds = time.time()

    def time(self) -> float:
        return self.seconds

    def utc_now(self) -> datetime:
        return datetime.fromtimestamp(self.seconds, timezone.utc)

    def advance(self, elapsed: timedelta) -> None:
        self.seconds += elapsed.total_seconds()


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """Drives entry expiry and staleness, diskcache's and fakeredis's expiry, and Redis cooldowns.

    The event loop, sleeps and lock timeouts keep real time.
    """
    clock = Clock()
    monkeypatch.setattr("time.time", clock.time)
    monkeypatch.setattr("hypercache.types.utc_now", clock.utc_now)
    monkeypatch.setattr("hypercache.service.utc_now", clock.utc_now)
    monkeypatch.setattr("hypercache.redis_store.time", SimpleNamespace(monotonic=clock.time))
    return clock
