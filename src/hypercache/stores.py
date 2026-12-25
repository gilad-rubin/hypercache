from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

from .redis_store import RedisCacheStore as RedisCacheStore
from .types import CacheEntry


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
    """Disk-backed store. The directory and its database are created on the
    first read or write, not at construction: constructing a store is what
    rendering a configuration form does to every component it describes, and
    that must leave no cache files behind."""

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = Path(cache_dir)
        self._cache: Any | None = None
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
                self._cache = dc.Cache(str(self._cache_dir))
            return self._cache

    def get(self, key: str) -> CacheEntry | None:
        return self._open().get(key)

    def set(self, key: str, entry: CacheEntry, ttl: timedelta | None = None) -> None:
        expire = None if ttl is None else ttl.total_seconds()
        self._open().set(key, entry, expire=expire)

    def delete(self, key: str) -> None:
        self._open().pop(key, None)

    def clear(self) -> None:
        self._open().clear()

    def items(self) -> Iterator[tuple[str, CacheEntry]]:
        cache = self._open()
        for key in cache.iterkeys():
            entry = cache.get(key)
            if entry is not None:
                yield key, entry

    def close(self) -> None:
        with self._open_lock:
            cache = self._cache
            if cache is None:
                return None
            cache.close()
