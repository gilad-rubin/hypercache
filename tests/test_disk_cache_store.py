"""What a disk cache does with an entry it cannot read, a busy database and a full folder."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import diskcache
import pytest

from hypercache import (
    CacheEntry,
    CachePolicy,
    CacheService,
    DiskCacheStore,
    MemoryStore,
    cached,
)

NOW = datetime.now(timezone.utc)
AT_ONCE = 0.2
LONG = "x" * 50_000


class Gone:
    """A class that a later version of the program no longer has."""


def lose_the_class(folder: Path, monkeypatch) -> None:
    monkeypatch.delattr(sys.modules[__name__], "Gone")


def lose_the_module(folder: Path, monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "a_module_since_removed")


def write_garbage(folder: Path, monkeypatch) -> None:
    with sqlite3.connect(folder / "cache.db") as database:
        database.execute("UPDATE Cache SET value = ? WHERE key = 'spoiled'", (b"\x80\x04garbage",))
    database.close()


def cut_the_file_short(folder: Path, monkeypatch) -> None:
    (kept,) = folder.rglob("*.val")
    kept.write_bytes(kept.read_bytes()[:100])


@pytest.fixture(
    params=[
        pytest.param(lose_the_class, id="its class is gone"),
        pytest.param(lose_the_module, id="its module is gone"),
        pytest.param(write_garbage, id="its bytes are garbage"),
        pytest.param(cut_the_file_short, id="its file is cut short"),
    ]
)
def spoiled(request, tmp_path, monkeypatch) -> CacheService:
    """A disk cache with one unreadable entry, first in order, among good ones."""
    module = ModuleType("a_module_since_removed")
    exec("class Kept: pass", module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    value = {lose_the_class: Gone(), lose_the_module: module.Kept(), cut_the_file_short: LONG}
    service = CacheService(DiskCacheStore(tmp_path))
    service.put("spoiled", value.get(request.param, "v"), payload={"operation": "embed"})
    service.put("tested", "v", payload={"operation": "embed"})
    service.put("untouched", "v", payload={"operation": "ask"})
    expired = CacheEntry(value="v", created_at=NOW, expires_at=NOW - timedelta(seconds=1))
    service._store.set("until yesterday", expired)
    request.param(tmp_path, monkeypatch)
    return service


def list_rows(service: CacheService) -> list[str]:
    return list(service._store._open().iterkeys())


def test_expired_entries_are_deleted_past_an_unreadable_one(spoiled, caplog):
    assert spoiled.delete_expired() == 1
    assert list_rows(spoiled) == ["tested", "untouched"]
    assert "'spoiled'" in caplog.text


def test_matching_entries_are_deleted_past_an_unreadable_one(spoiled):
    assert spoiled.delete_matching(operation="embed") == 1
    assert list_rows(spoiled) == ["until yesterday", "untouched"]


def test_everything_is_cleared_past_an_unreadable_entry(spoiled):
    spoiled.clear()

    assert list_rows(spoiled) == []


def test_an_unreadable_entry_is_a_miss_and_is_evicted(spoiled, caplog):
    assert spoiled.get_entry("spoiled") is None
    assert "'spoiled'" in caplog.text
    assert "spoiled" not in list_rows(spoiled)


def test_an_unreadable_entry_is_deleted_by_its_key(spoiled, caplog):
    spoiled.delete("spoiled")

    assert "spoiled" not in list_rows(spoiled)
    assert caplog.records == []


def test_a_method_is_cleared_past_an_unreadable_entry_of_another(spoiled):
    class Embedder:
        cache: CacheService | None

        def __init__(self) -> None:
            self.cache = spoiled

        @cached()
        def embed(self, text: str) -> str:
            return text

    embedder = Embedder()
    embedder.embed("a")

    assert Embedder.embed.clear(embedder) == 1


def test_what_another_program_keeps_in_the_folder_is_left_alone(tmp_path):
    with diskcache.Cache(str(tmp_path)) as another:
        another["theirs"] = {"not": "an entry"}
    service = CacheService.disk(tmp_path)
    service.put("ours", "v", payload={"operation": "embed"})

    assert service.delete_expired() == 0
    assert service.delete_matching(operation="embed") == 1
    assert list_rows(service) == ["theirs"]


def test_a_database_that_fails_is_not_taken_for_an_unreadable_entry(tmp_path, monkeypatch):
    service = CacheService.disk(tmp_path)
    service.put("k", "v")

    def fail(*_args: Any, **_options: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as failing:
        failing.setattr(diskcache.Cache, "get", fail)
        with pytest.raises(sqlite3.OperationalError):
            service.delete_expired()

    assert service.get("k") == "v"


async def answer() -> str:
    return "computed"


async def ask(service: CacheService, policy: CachePolicy = CachePolicy(), **inputs: Any) -> Any:
    return await service.arun(
        instance="Asker",
        operation="ask",
        version="v1",
        inputs=inputs,
        policy=policy,
        compute=answer,
    )


async def find_longest_stall(work: Any) -> float:
    """The longest the event loop stood still while `work` ran."""
    stalls = [0.0]

    async def tick() -> None:
        while True:
            since = time.monotonic()
            await asyncio.sleep(0.005)
            stalls.append(time.monotonic() - since - 0.005)

    ticking = asyncio.create_task(tick())
    await asyncio.sleep(0)
    await work
    await asyncio.sleep(0.01)
    ticking.cancel()
    return max(stalls)


def keep_the_database_busy(folder: Path, seconds: float) -> None:
    """Write to the folder's database as another program would: nobody else can until it is done."""
    connection = sqlite3.connect(folder / "cache.db", isolation_level=None, check_same_thread=False)
    connection.execute("BEGIN IMMEDIATE")

    def finish() -> None:
        connection.execute("COMMIT")
        connection.close()

    threading.Timer(seconds, finish).start()


async def write(service: CacheService) -> None:
    assert (await ask(service, question="new")).source == "compute"


async def refresh(service: CacheService) -> None:
    policy = CachePolicy(stale=timedelta(0), refresh_in_background=True)
    assert (await ask(service, policy, question="kept")).is_refreshing
    await asyncio.gather(*service._refresh_tasks)


async def evict(service: CacheService) -> None:
    service.delete((await ask(service, question="kept")).key)
    assert (await ask(service, question="kept")).source == "compute"


@pytest.mark.parametrize("work", [write, refresh, evict])
def test_a_busy_disk_never_holds_the_event_loop(tmp_path, work):
    async def run() -> float:
        service = CacheService.disk(tmp_path)
        await ask(service, question="kept")
        keep_the_database_busy(tmp_path, seconds=0.6)
        return await find_longest_stall(work(service))

    assert asyncio.run(run()) < AT_ONCE


@pytest.mark.parametrize(
    ("declared", "is_on_the_loop"),
    [({"waits_on_io": True}, False), ({"waits_on_network": True}, False), ({}, True)],
)
def test_a_store_says_whether_it_waits(declared, is_on_the_loop):
    class Recording(MemoryStore):
        def set(self, *args: Any, **options: Any) -> None:
            self.wrote_on = threading.current_thread()
            super().set(*args, **options)

    store = type("Declared", (Recording,), declared)()
    asyncio.run(ask(CacheService(store)))

    assert (store.wrote_on is threading.main_thread()) is is_on_the_loop


def fill(service: CacheService, entries: int = 60) -> int:
    """Write 50 KB entries, three megabytes by default, and count the entries still kept."""
    for number in range(entries):
        service.put(f"{number:03}", LONG)
    return sum(1 for _ in service._store.items())


def test_a_full_folder_drops_its_oldest_entries_and_says_so_first(tmp_path, caplog):
    service = CacheService.disk(tmp_path, max_size_bytes=1_000_000)
    assert fill(service, entries=5) == 5
    assert caplog.records == []

    assert fill(service) <= 20
    assert (service.get("000"), service.get("059")) == (None, LONG)
    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    assert str(tmp_path) in warning.getMessage()
    assert "max_size_bytes=1000000" in warning.getMessage()


def test_without_a_limit_nothing_is_dropped_whatever_the_folder_had(tmp_path, caplog):
    CacheService.disk(tmp_path, max_size_bytes=1_000_000).put("first", "v")

    assert fill(CacheService.disk(tmp_path, max_size_bytes=None)) == 61
    assert caplog.records == []


def test_a_limit_holds_in_a_folder_that_had_none(tmp_path):
    CacheService.disk(tmp_path, max_size_bytes=None).put("first", "v")

    assert fill(CacheService.disk(tmp_path, max_size_bytes=1_000_000)) <= 20


def test_the_limit_is_one_gibibyte_unless_told_otherwise(tmp_path):
    cache = DiskCacheStore(tmp_path)._open()

    assert (cache.size_limit, cache.eviction_policy) == (1024**3, "least-recently-stored")


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_that_would_keep_nothing_is_refused(tmp_path, limit):
    with pytest.raises(ValueError, match="max_size_bytes"):
        DiskCacheStore(tmp_path, max_size_bytes=limit)
