from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from weakref import WeakSet

from .keys import build_key, instance_name, make_key
from .observer import CacheTelemetry, _emit
from .redis_store import CacheUnavailable
from .stores import (
    DEFAULT_MAX_DISK_BYTES,
    CacheStore,
    DiskCacheStore,
    MemoryStore,
    RedisCacheStore,
)
from .types import CacheEntry, CacheKey, CacheMode, CachePolicy, CacheResult, utc_now

log = logging.getLogger(__name__)
T = TypeVar("T")
_active_flight_keys: ContextVar[frozenset[str]] = ContextVar(
    "hypercache_active_flight_keys", default=frozenset()
)


def _start_store_threads() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(thread_name_prefix="hypercache-store")


_store_threads = _start_store_threads()
_services: WeakSet[CacheService] = WeakSet()


@dataclass(frozen=True)
class _Flight:
    future: Future[CacheResult]
    is_leader: bool
    refresh_after: bool = False


@dataclass(frozen=True)
class _ActiveFlight:
    future: Future[CacheResult]
    mode: CacheMode


@dataclass
class _Eviction:
    """One key's eviction that waits for a store thread; whoever carries it out holds `lock`."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    is_due: bool = True


class _LeaderStopped(Exception):
    """A flight ended with no answer because its leader was stopped.

    Each waiter asks again. No caller sees this."""


class CacheService:
    def __init__(self, store: CacheStore) -> None:
        self._store = store
        self._refreshing: set[str] = set()
        self._refresh_lock = threading.Lock()
        # The event loop holds only weak refs to tasks; without this set a
        # background refresh task can be garbage-collected mid-flight.
        self._refresh_tasks: set[asyncio.Task[None]] = set()
        self._flights: dict[str, _ActiveFlight] = {}
        self._flight_lock = threading.Lock()
        self._evictions: dict[str, _Eviction] = {}
        self._eviction_lock = threading.Lock()
        self._closed = False
        _services.add(self)

    def _forget_other_threads(self) -> None:
        """In a forked child: let go of work that only the parent's other threads can finish.

        A computation of the forking thread's own stays, so asking for it again is still refused."""
        self._refresh_lock = threading.Lock()
        self._flight_lock = threading.Lock()
        self._eviction_lock = threading.Lock()
        self._refreshing = set()
        own = _active_flight_keys.get()
        self._flights = {key: flight for key, flight in self._flights.items() if key in own}
        self._evictions = {key: _Eviction() for key in self._evictions}

    @classmethod
    def memory(cls, *, max_entries: int = 1024) -> CacheService:
        return cls(MemoryStore(max_entries=max_entries))

    @classmethod
    def disk(
        cls, cache_dir: Path, *, max_size_bytes: int | None = DEFAULT_MAX_DISK_BYTES
    ) -> CacheService:
        return cls(DiskCacheStore(cache_dir, max_size_bytes=max_size_bytes))

    @classmethod
    def redis(cls, url: str | None = None, **options: Any) -> CacheService:
        return cls(RedisCacheStore(url, **options))

    @staticmethod
    def make_key(payload: Mapping[str, Any]) -> str:
        return make_key(payload)

    def get(self, key: str) -> Any | None:
        try:
            entry = self.get_entry(key)
        except CacheUnavailable:
            return None
        except Exception:
            log.exception(
                "Failed to read cache entry for key %s; treating it as missing.",
                key,
            )
            return None
        if entry is None:
            return None
        return entry.value

    def get_entry(self, key: str) -> CacheEntry | None:
        self._settle_eviction(key)
        entry = self._store.get(key)
        if entry is None:
            return None
        if entry.is_expired():
            self._store.delete(key)
            return None
        return entry

    def put(
        self,
        key: str,
        value: Any,
        *,
        payload: Mapping[str, Any] | None = None,
        ttl: timedelta | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        ttl_value = _coerce_ttl(ttl=ttl, ttl_seconds=ttl_seconds)
        now = utc_now()
        expires_at = None if ttl_value is None else now + ttl_value
        entry = CacheEntry(
            value=value,
            created_at=now,
            expires_at=expires_at,
            payload=dict(payload or {}),
        )
        self._settle_eviction(key)
        self._store.set(key, entry, ttl_value)

    def delete(self, key: str) -> None:
        """Evict `key`. A store's failure is logged, never raised over what the caller cleans up.

        On an event loop a store that waits on a disk or a network is asked from another thread,
        and this returns at once. A later read or write of `key` here comes after the eviction.
        """
        if self._waits_on_io() and _is_on_event_loop():
            with self._eviction_lock:
                self._evictions.setdefault(key, _Eviction()).is_due = True
            _store_threads.submit(copy_context().run, self._settle_eviction, key)
        else:
            self._evict(key)

    def _settle_eviction(self, key: str) -> None:
        """Carry out the eviction of `key` still due, or wait for the caller already at it.

        Nobody waits for the thread queue: with every store thread waiting, it would never move.
        """
        eviction = self._evictions.get(key)
        if eviction is None:
            return
        with eviction.lock:
            with self._eviction_lock:
                if not eviction.is_due:
                    return
                eviction.is_due = False
            self._evict(key)
            with self._eviction_lock:
                if not eviction.is_due:
                    del self._evictions[key]

    def _evict(self, key: str) -> None:
        try:
            self._store.delete(key)
        except Exception:
            log.warning(
                "Failed to evict cache entry for key %s; it stays in the store.", key, exc_info=True
            )

    def clear(self) -> None:
        self._store.clear()

    def delete_expired(self) -> int:
        keys_to_delete = [key for key, entry in self._store.items() if entry.is_expired()]
        for key in keys_to_delete:
            self._store.delete(key)
        return len(keys_to_delete)

    def delete_matching(
        self,
        *,
        instance: Any = None,
        operation: str | None = None,
        version: str | None = None,
        predicate: Callable[[str, CacheEntry], bool] | None = None,
        method_name: str | None = None,
    ) -> int:
        instance_obj = instance if instance is not None and not isinstance(instance, str) else None
        instance_value = instance_name(instance_obj) if instance_obj is not None else instance
        target_operation = operation or method_name

        keys_to_delete: list[str] = []
        for key, entry in self._store.items():
            payload = entry.payload
            if instance_value is not None and payload.get("instance") != instance_value:
                continue
            if target_operation is not None and payload.get("operation") != target_operation:
                continue
            if version is not None and payload.get("version") != version:
                continue
            if predicate is not None and not predicate(key, entry):
                continue
            keys_to_delete.append(key)

        for key in keys_to_delete:
            self._store.delete(key)
        return len(keys_to_delete)

    def close(self) -> None:
        with self._flight_lock, self._refresh_lock:
            if self._closed:
                return
            if self._flights or self._refreshing:
                raise RuntimeError(
                    "Cannot close CacheService while cache computations or refreshes are active."
                )
            self._closed = True
            self._store.close()

    def run(
        self,
        *,
        instance: Any,
        operation: str,
        version: str,
        inputs: Mapping[str, Any],
        policy: CachePolicy,
        compute: Callable[[], T],
        config: dict[str, Any] | None = None,
        mode: CacheMode = CacheMode.NORMAL,
        serialize: Callable[[T], Any] | None = None,
        deserialize: Callable[[Any], T] | None = None,
    ) -> CacheResult:
        self._ensure_open()
        request = build_key(
            instance=instance,
            operation=operation,
            version=version,
            inputs=inputs,
            config=config,
        )

        def start_refresh() -> bool:
            return self._refresh_in_thread(
                key=request.key,
                payload=request.payload,
                policy=policy,
                compute=compute,
                serialize=serialize,
            )

        while True:
            prepared = self._prepare_call(
                request=request,
                policy=policy,
                mode=mode,
                deserialize=deserialize,
                operation=operation,
                start_refresh=start_refresh,
            )
            if isinstance(prepared, CacheResult):
                return prepared
            if prepared is None:
                return self._complete_miss(
                    request,
                    compute(),
                    policy=policy,
                    serialize=serialize,
                    mode=mode,
                    operation=operation,
                )
            if prepared.is_leader:
                return self._run_leader(
                    request,
                    prepared.future,
                    policy=policy,
                    mode=mode,
                    compute=compute,
                    serialize=serialize,
                    deserialize=deserialize,
                    operation=operation,
                    start_refresh=start_refresh,
                )
            try:
                result = prepared.future.result()
            except _LeaderStopped:
                continue
            except Exception:
                if prepared.refresh_after:
                    continue
                raise
            if not prepared.refresh_after:
                return self._complete_shared(result, mode=mode, operation=operation)

    async def arun(
        self,
        *,
        instance: Any,
        operation: str,
        version: str,
        inputs: Mapping[str, Any],
        policy: CachePolicy,
        compute: Callable[[], Awaitable[T]],
        config: dict[str, Any] | None = None,
        mode: CacheMode = CacheMode.NORMAL,
        serialize: Callable[[T], Any] | None = None,
        deserialize: Callable[[Any], T] | None = None,
    ) -> CacheResult:
        self._ensure_open()
        request = build_key(
            instance=instance,
            operation=operation,
            version=version,
            inputs=inputs,
            config=config,
        )

        def start_refresh() -> bool:
            return self._refresh_in_background(
                key=request.key,
                payload=request.payload,
                policy=policy,
                compute=compute,
                serialize=serialize,
            )

        while True:
            prepared = await self._aprepare_call(
                request=request,
                policy=policy,
                mode=mode,
                deserialize=deserialize,
                operation=operation,
                start_refresh=start_refresh,
            )
            if isinstance(prepared, CacheResult):
                return prepared
            if prepared is None:
                return self._complete_miss(
                    request,
                    await compute(),
                    policy=policy,
                    serialize=serialize,
                    mode=mode,
                    operation=operation,
                )
            if prepared.is_leader:
                return await self._arun_leader(
                    request,
                    prepared.future,
                    policy=policy,
                    mode=mode,
                    compute=compute,
                    serialize=serialize,
                    deserialize=deserialize,
                    operation=operation,
                    start_refresh=start_refresh,
                )
            try:
                result = await self._await_flight(prepared.future)
            except _LeaderStopped:
                continue
            except Exception:
                if prepared.refresh_after:
                    continue
                raise
            if not prepared.refresh_after:
                return self._complete_shared(result, mode=mode, operation=operation)

    def _prepare_call(
        self,
        *,
        request: CacheKey,
        policy: CachePolicy,
        mode: CacheMode,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult | _Flight | None:
        cached = self._read_hit(
            request=request,
            policy=policy,
            mode=mode,
            deserialize=deserialize,
            operation=operation,
            start_refresh=start_refresh,
        )
        return self._begin_call(cached, request.key, mode)

    async def _aprepare_call(
        self,
        *,
        request: CacheKey,
        policy: CachePolicy,
        mode: CacheMode,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult | _Flight | None:
        cached = await self._aread_hit(
            request=request,
            policy=policy,
            mode=mode,
            deserialize=deserialize,
            operation=operation,
            start_refresh=start_refresh,
        )
        return self._begin_call(cached, request.key, mode)

    def _begin_call(
        self, cached: CacheResult | None, key: str, mode: CacheMode
    ) -> CacheResult | _Flight | None:
        if cached is not None:
            return cached
        if mode is CacheMode.BYPASS:
            return None
        return self._begin_flight(key, mode)

    def _run_leader(
        self,
        request: CacheKey,
        flight: Future[CacheResult],
        *,
        policy: CachePolicy,
        mode: CacheMode,
        compute: Callable[[], T],
        serialize: Callable[[T], Any] | None,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult:
        with self._lead_flight(request.key, flight):
            result = self._read_hit(
                request=request,
                policy=policy,
                mode=mode,
                deserialize=deserialize,
                operation=operation,
                start_refresh=start_refresh,
            )
            if result is None:
                result = self._complete_miss(
                    request,
                    compute(),
                    policy=policy,
                    serialize=serialize,
                    mode=mode,
                    operation=operation,
                )
            self._finish_flight(request.key, flight, result)
            return result

    async def _arun_leader(
        self,
        request: CacheKey,
        flight: Future[CacheResult],
        *,
        policy: CachePolicy,
        mode: CacheMode,
        compute: Callable[[], Awaitable[T]],
        serialize: Callable[[T], Any] | None,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult:
        with self._lead_flight(request.key, flight):
            result = await self._aread_hit(
                request=request,
                policy=policy,
                mode=mode,
                deserialize=deserialize,
                operation=operation,
                start_refresh=start_refresh,
            )
            if result is not None:
                self._finish_flight(request.key, flight, result)
                return result
            value, wrote = await compute(), False
            try:
                wrote = await self._off_loop(
                    self._write_value,
                    key=request.key,
                    payload=request.payload,
                    value=value,
                    policy=policy,
                    serialize=serialize,
                )
            finally:
                result = self._report_miss(
                    request, value, wrote=wrote, mode=mode, operation=operation
                )
                self._finish_flight(request.key, flight, result)
            return result

    def _waits_on_io(self) -> bool:
        """A store may still say so under the flag's first name, `waits_on_network`."""
        return any(
            getattr(self._store, name, False) for name in ("waits_on_io", "waits_on_network")
        )

    async def _off_loop(self, call: Callable[..., T], /, **arguments: Any) -> T:
        """`call`, on the store threads when the store waits on a disk or a network.

        A cancelled caller leaves once the call has ended, so what it evicts next is not written
        after.
        """
        if not self._waits_on_io():
            return call(**arguments)
        work = asyncio.get_running_loop().run_in_executor(
            _store_threads, partial(copy_context().run, partial(call, **arguments))
        )
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait({work})
            raise

    async def _aread_hit(
        self,
        *,
        request: CacheKey,
        policy: CachePolicy,
        mode: CacheMode,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult | None:
        cached = await self._off_loop(
            self._read_cached_value,
            key=request.key,
            payload=request.payload,
            policy=policy,
            mode=mode,
            deserialize=deserialize,
        )
        if cached is None:
            return None
        return self._complete_hit(
            cached,
            mode=mode,
            operation=operation,
            start_refresh=start_refresh,
        )

    def _read_hit(
        self,
        *,
        request: CacheKey,
        policy: CachePolicy,
        mode: CacheMode,
        deserialize: Callable[[Any], T] | None,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult | None:
        cached = self._read_cached_value(
            key=request.key,
            payload=request.payload,
            policy=policy,
            mode=mode,
            deserialize=deserialize,
        )
        if cached is None:
            return None
        return self._complete_hit(
            cached,
            mode=mode,
            operation=operation,
            start_refresh=start_refresh,
        )

    @contextmanager
    def _lead_flight(
        self,
        key: str,
        flight: Future[CacheResult],
    ) -> Iterator[None]:
        active_token = _active_flight_keys.set(_active_flight_keys.get() | {key})
        try:
            yield
        except Exception as error:
            self._fail_flight(key, flight, error)
            raise
        except BaseException:
            self._fail_flight(key, flight, _LeaderStopped())
            raise
        finally:
            _active_flight_keys.reset(active_token)

    def _ensure_open(self) -> None:
        with self._flight_lock:
            if self._closed:
                raise RuntimeError("CacheService is closed.")

    def _begin_flight(self, key: str, mode: CacheMode) -> _Flight:
        with self._flight_lock:
            if self._closed:
                raise RuntimeError("CacheService is closed.")
            active = self._flights.get(key)
            if active is not None:
                if key in _active_flight_keys.get():
                    raise RuntimeError(
                        "A cache computation requested the same cache key recursively; "
                        "joining its own single-flight would deadlock."
                    )
                return _Flight(
                    future=active.future,
                    is_leader=False,
                    refresh_after=mode is CacheMode.REFRESH and active.mode is CacheMode.NORMAL,
                )
            flight = Future()
            self._flights[key] = _ActiveFlight(future=flight, mode=mode)
            return _Flight(future=flight, is_leader=True)

    async def _await_flight(self, flight: Future[CacheResult]) -> CacheResult:
        wrapped = asyncio.wrap_future(flight)
        try:
            return await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            # Shielding keeps one cancelled waiter from cancelling the shared
            # concurrent future. Consume a later leader exception so the
            # abandoned asyncio wrapper does not emit an unhandled warning.
            wrapped.add_done_callback(_consume_future_exception)
            raise

    def _finish_flight(
        self,
        key: str,
        flight: Future[CacheResult],
        result: CacheResult,
    ) -> None:
        with self._flight_lock:
            flight.set_result(result)
            active = self._flights.get(key)
            if active is not None and active.future is flight:
                self._flights.pop(key)

    def _fail_flight(
        self,
        key: str,
        flight: Future[CacheResult],
        error: Exception,
    ) -> None:
        with self._flight_lock:
            if not flight.done():
                flight.set_exception(error)
            active = self._flights.get(key)
            if active is not None and active.future is flight:
                self._flights.pop(key)

    def _complete_shared(
        self,
        result: CacheResult,
        *,
        mode: CacheMode,
        operation: str,
    ) -> CacheResult:
        served_from_cache = result.source == "cache"
        _emit(
            CacheTelemetry(
                hit=served_from_cache,
                stale=result.is_stale,
                refreshing=False,
                wrote=False,
                mode=self._mode_str(mode),
                instance=str(result.payload.get("instance", "")),
                operation=operation,
                shared=not served_from_cache,
            )
        )
        if served_from_cache:
            return result
        return replace(result, source="shared")

    def _complete_hit(
        self,
        cached: CacheResult,
        *,
        mode: CacheMode,
        operation: str,
        start_refresh: Callable[[], bool],
    ) -> CacheResult:
        refreshing = cached.is_stale and start_refresh()
        _emit(
            CacheTelemetry(
                hit=True,
                stale=cached.is_stale,
                refreshing=refreshing,
                wrote=False,
                mode=self._mode_str(mode),
                instance=str(cached.payload.get("instance", "")),
                operation=operation,
            )
        )
        if refreshing:
            return replace(cached, is_refreshing=True)
        return cached

    def _complete_miss(
        self,
        request: CacheKey,
        value: Any,
        *,
        policy: CachePolicy,
        serialize: Callable[[Any], Any] | None,
        mode: CacheMode,
        operation: str,
    ) -> CacheResult:
        wrote = mode is not CacheMode.BYPASS and self._write_value(
            key=request.key,
            payload=request.payload,
            value=value,
            policy=policy,
            serialize=serialize,
        )
        return self._report_miss(request, value, wrote=wrote, mode=mode, operation=operation)

    def _report_miss(
        self,
        request: CacheKey,
        value: Any,
        *,
        wrote: bool,
        mode: CacheMode,
        operation: str,
    ) -> CacheResult:
        _emit(
            CacheTelemetry(
                hit=False,
                stale=False,
                refreshing=False,
                wrote=wrote,
                mode=self._mode_str(mode),
                instance=str(request.payload.get("instance", "")),
                operation=operation,
            )
        )
        return CacheResult(
            value=value,
            source="compute",
            key=request.key,
            payload=request.payload,
        )

    def _read_cached_value(
        self,
        *,
        key: str,
        payload: Mapping[str, Any],
        policy: CachePolicy,
        mode: CacheMode,
        deserialize: Callable[[Any], T] | None = None,
    ) -> CacheResult | None:
        if mode in {CacheMode.BYPASS, CacheMode.REFRESH}:
            return None

        try:
            entry = self.get_entry(key)
        except CacheUnavailable:
            return None
        except Exception:
            log.exception(
                "Failed to read cache entry for key %s; recomputing without cache.",
                key,
            )
            return None
        if entry is None:
            return None

        try:
            value = deserialize(entry.value) if deserialize else entry.value
        except Exception:
            log.warning(
                "Failed to deserialize cache entry for key %s (instance=%s operation=%s); "
                "evicting and recomputing.",
                key,
                payload.get("instance"),
                payload.get("operation"),
                exc_info=True,
            )
            self.delete(key)
            return None
        if not entry.is_stale(policy.stale):
            return CacheResult(
                value=value,
                source="cache",
                key=key,
                payload=payload,
            )
        if not policy.refresh_in_background:
            return None
        return CacheResult(
            value=value,
            source="cache",
            key=key,
            payload=payload,
            is_stale=True,
        )

    def _write_value(
        self,
        *,
        key: str,
        payload: Mapping[str, Any],
        value: T,
        policy: CachePolicy,
        serialize: Callable[[T], Any] | None = None,
    ) -> bool:
        if value is None and not policy.cache_none:
            return False

        try:
            stored_value = serialize(value) if serialize else value
        except Exception:
            log.exception(
                "Failed to serialize cache value for key %s; the computed value is "
                "returned to the caller but NOT cached.",
                key,
            )
            return False
        now = utc_now()
        expires_at = None if policy.ttl is None else now + policy.ttl
        entry = CacheEntry(
            value=stored_value,
            created_at=now,
            expires_at=expires_at,
            payload=dict(payload),
        )
        try:
            self._settle_eviction(key)
            self._store.set(key, entry, policy.ttl)
        except CacheUnavailable:
            return False
        except Exception:
            log.exception(
                "Failed to write cache entry for key %s; the computed value is "
                "returned to the caller but NOT cached.",
                key,
            )
            return False
        return True

    @staticmethod
    def _mode_str(mode: CacheMode) -> str:
        if mode is CacheMode.BYPASS:
            return "bypass"
        if mode is CacheMode.REFRESH:
            return "refresh_forced"
        return "normal"

    def _begin_refresh(self, key: str) -> bool:
        with self._refresh_lock:
            if key in self._refreshing:
                return False
            self._refreshing.add(key)
            return True

    def _end_refresh(self, key: str) -> None:
        with self._refresh_lock:
            self._refreshing.discard(key)

    def _refresh_in_thread(
        self,
        *,
        key: str,
        payload: Mapping[str, Any],
        policy: CachePolicy,
        compute: Callable[[], T],
        serialize: Callable[[T], Any] | None = None,
    ) -> bool:
        if not self._begin_refresh(key):
            return False

        def runner() -> None:
            try:
                value = compute()
                self._write_value(
                    key=key,
                    payload=payload,
                    value=value,
                    policy=policy,
                    serialize=serialize,
                )
            except Exception:
                log.exception("Background cache refresh failed for key %s", key)
            finally:
                self._end_refresh(key)

        thread = threading.Thread(target=runner, daemon=True)
        try:
            thread.start()
        except Exception:
            self._end_refresh(key)
            log.exception("Failed to start background cache refresh for key %s", key)
            return False
        return True

    def _refresh_in_background(
        self,
        *,
        key: str,
        payload: Mapping[str, Any],
        policy: CachePolicy,
        compute: Callable[[], Awaitable[T]],
        serialize: Callable[[T], Any] | None = None,
    ) -> bool:
        if not self._begin_refresh(key):
            return False

        async def runner() -> None:
            try:
                value = await compute()
                await self._off_loop(
                    self._write_value,
                    key=key,
                    payload=payload,
                    value=value,
                    policy=policy,
                    serialize=serialize,
                )
            except Exception:
                log.exception("Background cache refresh failed for key %s", key)
            finally:
                self._end_refresh(key)

        refresh = runner()
        try:
            task = asyncio.get_running_loop().create_task(refresh)
        except Exception:
            refresh.close()
            self._end_refresh(key)
            log.exception("Failed to start background cache refresh for key %s", key)
            return False
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)
        return True


def _coerce_ttl(*, ttl: timedelta | None, ttl_seconds: int | None) -> timedelta | None:
    if ttl is not None and ttl_seconds is not None:
        raise ValueError("Pass either ttl or ttl_seconds, not both")
    if ttl is not None:
        return ttl
    if ttl_seconds is not None:
        return timedelta(seconds=ttl_seconds)
    return None


def _is_on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _consume_future_exception(future: asyncio.Future[CacheResult]) -> None:
    if not future.cancelled():
        future.exception()


def _forget_the_parents_threads() -> None:
    global _store_threads
    _store_threads = _start_store_threads()
    for service in list(_services):
        service._forget_other_threads()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_the_parents_threads)
