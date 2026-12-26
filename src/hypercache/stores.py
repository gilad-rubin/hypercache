from __future__ import annotations

import logging
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

from .redis_store import RedisCacheStore as RedisCacheStore
from .types import CacheEntry

log = logging.getLogger(__name__)

DEFAULT_MAX_DISK_BYTES = 1024**3
NEARLY_FULL = 0.9


class CacheStore(Protocol):
    def get(self, key: str) -> CacheEntry | None: ...

    def set(self, key: str, entry: CacheEntry, ttl: timedelta | None = None) -> None: ...

    def delete(self, key: str) -> None: ...

    def clear(self) -> None: ...

    def items(self) -> Iterator[tuple[str, CacheEntry]]: ...

    def close(self) -> None: ...


class MemoryStore:
    """In-memory LRU store. Thread-safe: background refreshes write from
    daemon threads, so every access serializes on one lock."""

    def __init__(self, *, max_entries: int = 1024) -> None:
        self._data: OrderedDict[str, CacheEntry] = OrderedDict()
        self._max_entries = max_entries
        self._lock = threading.Lock()

    def get(self, key: str) -> CacheEntry | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            self._data.move_to_end(key)
            return entry

    def set(self, key: str, entry: CacheEntry, ttl: timedelta | None = None) -> None:
        del ttl
        with self._lock:
            self._data[key] = entry
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def items(self) -> Iterator[tuple[str, CacheEntry]]:
        with self._lock:
            snapshot = list(self._data.items())
        yield from snapshot

    def close(self) -> None:
        return None


class DiskCacheStore:
    """Disk-backed store, of at most `max_size_bytes` (1 GiB) unless that is None.

    Past the limit each write drops the oldest entries; a warning comes first, at 90% of it.
    The folder and its database are created on the first read or write, so describing a store
    leaves no files behind."""

    waits_on_io = True

    def __init__(
        self, cache_dir: Path, *, max_size_bytes: int | None = DEFAULT_MAX_DISK_BYTES
    ) -> None:
        if max_size_bytes is not None and max_size_bytes <= 0:
            raise ValueError("max_size_bytes must be positive, or None for no limit")
        self._cache_dir = Path(cache_dir)
        self._max_size_bytes = max_size_bytes
        self._has_warned = False
        self._cache: Any | None = None
        self._database_errors: tuple[type[Exception], ...] = (sqlite3.Error,)
        self._open_lock = threading.Lock()

    def _open(self) -> Any:
        cache = self._cache
        if cache is not None:
            return cache
        with self._open_lock:
            if self._cache is None:
                try:
                    import diskcache as dc
                except ModuleNotFoundError as exc:  # pragma: no cover
                    raise ModuleNotFoundError(
                        "DiskCacheStore requires `diskcache`. Install it with "
                        "`pip install diskcache` (a base dependency of hypercache; a missing "
                        "module means a broken install)."
                    ) from exc
                self._database_errors = (sqlite3.Error, dc.Timeout)
                self._cache = dc.Cache(str(self._cache_dir), **self._limits())
            return self._cache

    def _limits(self) -> dict[str, Any]:
        """Both settings stay in the folder's database, so each opening states them."""
        if self._max_size_bytes is None:
            return {"eviction_policy": "none"}
        return {"eviction_policy": "least-recently-stored", "size_limit": self._max_size_bytes}

    def get(self, key: str) -> CacheEntry | None:
        """The entry under `key`; one that no longer unpickles is logged, evicted and missing."""
        cache = self._open()
        try:
            return cache.get(key)
        except self._database_errors:
            raise
        except Exception as exc:
            log.warning(
                "Unreadable cache entry %r in %s: %s: %s",
                key,
                self._cache_dir,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
        self.delete(key)
        return None

    def set(self, key: str, entry: CacheEntry, ttl: timedelta | None = None) -> None:
        expire = None if ttl is None else ttl.total_seconds()
        cache = self._open()
        cache.set(key, entry, expire=expire)
        self._warn_when_nearly_full(cache)

    def _warn_when_nearly_full(self, cache: Any) -> None:
        if self._max_size_bytes is None or self._has_warned:
            return
        size = cache.volume()
        if size < self._max_size_bytes * NEARLY_FULL:
            return
        self._has_warned = True
        log.warning(
            "The disk cache in %s holds %s bytes of max_size_bytes=%s; past that, each write drops "
            "its oldest entries. Raise max_size_bytes, or pass None for no limit.",
            self._cache_dir,
            size,
            self._max_size_bytes,
        )

    def delete(self, key: str) -> None:
        self._open().delete(key)

    def clear(self) -> None:
        self._open().clear()

    def items(self) -> Iterator[tuple[str, CacheEntry]]:
        """Yield the readable entries and evict the unreadable; a value that is no entry stays."""
        for key in self._open().iterkeys():
            entry = self.get(key)
            if isinstance(entry, CacheEntry):
                yield key, entry

    def close(self) -> None:
        with self._open_lock:
            cache = self._cache
            if cache is None:
                return None
            cache.close()
