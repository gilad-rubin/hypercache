"""A forked child has none of its parent's threads, so it can wait for nothing they were doing."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from multiprocessing import get_context
from typing import Any

import fakeredis
import pytest

from hypercache import CachePolicy, CacheService, MemoryStore

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="this system does not fork")

HUNG = 3
REFRESHES = CachePolicy(stale=timedelta(0), refresh_in_background=True)


@pytest.fixture(autouse=True)
def has_no_store_threads_yet(monkeypatch) -> None:
    """The store threads serve the whole process, so other tests have started some."""
    monkeypatch.setattr("hypercache.service._store_threads", ThreadPoolExecutor())


def run_in_a_forked_child(work: Callable[[], None]) -> None:
    child = get_context("fork").Process(target=work)
    child.start()
    child.join(HUNG)
    is_hung = child.is_alive()
    if is_hung:
        child.kill()
        child.join()
    assert not is_hung, "the child hangs"
    assert child.exitcode == 0


def ask(
    service: CacheService,
    compute: Callable[[], Any],
    question: str = "a",
    policy: CachePolicy = CachePolicy(),
) -> Any:
    return service.run(
        instance="Asker",
        operation="ask",
        version="v1",
        inputs={"question": question},
        policy=policy,
        compute=compute,
    )


async def aask(service: CacheService, question: str) -> Any:
    async def answer() -> str:
        return f"about {question}"

    return await service.arun(
        instance="Asker",
        operation="ask",
        version="v1",
        inputs={"question": question},
        policy=CachePolicy(),
        compute=answer,
    )


class WaitingStore(MemoryStore):
    waits_on_io = True


def wait_until(is_so: Callable[[], object]) -> None:
    deadline = time.monotonic() + HUNG
    while not is_so():
        assert time.monotonic() < deadline
        time.sleep(0.005)


@pytest.fixture(params=["disk", "redis", "a store of one's own"])
def open_service(request, tmp_path) -> Callable[[], CacheService]:
    server = fakeredis.FakeServer()
    return {
        "disk": lambda: CacheService.disk(tmp_path),
        "redis": lambda: CacheService.redis(client=fakeredis.FakeRedis(server=server)),
        "a store of one's own": lambda: CacheService(WaitingStore()),
    }[request.param]


@pytest.mark.parametrize("has_asked", [True, False], ids=["after a call", "before any call"])
@pytest.mark.parametrize("is_inherited", [True, False], ids=["inherited", "of its own"])
def test_an_async_call_is_answered_in_a_forked_child(open_service, has_asked, is_inherited):
    service = open_service()
    if has_asked:
        asyncio.run(aask(service, "parent"))

    def work() -> None:
        used = service if is_inherited else open_service()
        assert asyncio.run(aask(used, "child")).source == "compute"
        assert asyncio.run(aask(used, "child")).source == "cache"

    run_in_a_forked_child(work)
    assert asyncio.run(aask(service, "parent")).value == "about parent"


def test_an_eviction_on_the_event_loop_is_carried_out_in_a_forked_child(open_service):
    service = open_service()
    key = asyncio.run(aask(service, "parent")).key

    async def evict() -> None:
        service.delete(key)
        while service._store.get(key) is not None:
            await asyncio.sleep(0.005)

    run_in_a_forked_child(lambda: asyncio.run(evict()))


def test_a_forked_child_computes_what_a_thread_of_its_parent_was_computing():
    service, begun, let_go = CacheService.memory(), threading.Event(), threading.Event()

    def compute() -> str:
        begun.set()
        let_go.wait(4 * HUNG)
        return "parent"

    computing = threading.Thread(target=ask, args=(service, compute))
    computing.start()
    assert begun.wait(HUNG)

    def work() -> None:
        assert ask(service, lambda: "child").value == "child"
        service.close()

    try:
        run_in_a_forked_child(work)
    finally:
        let_go.set()
        computing.join()
    assert ask(service, pytest.fail).value == "parent"


def test_a_forked_child_refreshes_what_a_thread_of_its_parent_was_refreshing():
    service, begun, let_go = CacheService.memory(), threading.Event(), threading.Event()

    def refresh() -> str:
        begun.set()
        let_go.wait(4 * HUNG)
        return "parent"

    ask(service, lambda: "first")
    assert ask(service, refresh, policy=REFRESHES).is_refreshing
    assert begun.wait(HUNG)

    def work() -> None:
        assert ask(service, lambda: "child", policy=REFRESHES).is_refreshing
        wait_until(lambda: ask(service, pytest.fail).value == "child")
        wait_until(lambda: not service._refreshing)
        service.close()

    try:
        run_in_a_forked_child(work)
    finally:
        let_go.set()


class SlowToEvict(WaitingStore):
    """Its parent's evictions wait for `let_go`, as behind a busy disk."""

    def __init__(self) -> None:
        super().__init__()
        self.parent, self.begun, self.let_go = os.getpid(), threading.Event(), threading.Event()

    def delete(self, key: str) -> None:
        if os.getpid() == self.parent:
            self.begun.set()
            self.let_go.wait(4 * HUNG)
        super().delete(key)


def test_a_forked_child_carries_out_what_a_thread_of_its_parent_was_evicting():
    store = SlowToEvict()
    service = CacheService(store)
    service.put("k", "old")

    async def evict() -> None:
        service.delete("k")

    asyncio.run(evict())
    assert store.begun.wait(HUNG)

    def work() -> None:
        assert service.get("k") is None

    try:
        run_in_a_forked_child(work)
    finally:
        store.let_go.set()


def test_a_child_forked_by_a_computation_still_cannot_ask_for_that_computation():
    service = CacheService.memory()

    def ask_again() -> None:
        with pytest.raises(RuntimeError, match="recursively"):
            ask(service, lambda: "child")

    def compute() -> str:
        run_in_a_forked_child(ask_again)
        return "parent"

    assert ask(service, compute).value == "parent"
