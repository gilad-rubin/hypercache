"""A shared computation its leader abandons passes to one waiting caller; its errors reach all.

Each test ends on `CacheService.close()`, which refuses while a key is left behind.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from hypercache import CacheMode, CachePolicy, CacheResult, CacheService, MemoryStore

pytestmark = pytest.mark.anyio

ANSWER = "the answer"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def cache():
    service = CacheService.memory()
    yield service
    service.close()


class Model:
    """The expensive call: it notes who started it, and answers once `let_go` is set."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.let_go = asyncio.Event()

    async def answer(self, caller: str) -> str:
        self.started.append(caller)
        await self.let_go.wait()
        return ANSWER


def ask(cache: CacheService, compute, mode: CacheMode = CacheMode.NORMAL):
    return cache.arun(
        instance="model",
        operation="answer",
        version="v1",
        inputs={"question": "q"},
        policy=CachePolicy(),
        compute=compute,
        mode=mode,
    )


def ask_in_thread(cache: CacheService, compute) -> CacheResult:
    return cache.run(
        instance="model",
        operation="answer",
        version="v1",
        inputs={"question": "q"},
        policy=CachePolicy(),
        compute=compute,
    )


async def settle() -> None:
    """Let every task run until it waits on something outside this loop's own callbacks."""
    for _ in range(20):
        await asyncio.sleep(0)


async def start(
    cache: CacheService, model: Model, *callers: str, mode: CacheMode = CacheMode.NORMAL
):
    """One task per caller, in order: the first to find no computation leads it."""
    tasks = []
    for caller in callers:
        tasks.append(
            asyncio.create_task(ask(cache, lambda caller=caller: model.answer(caller), mode))
        )
        await settle()
    return tasks


async def cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()


@pytest.mark.parametrize(
    "cancelled", [1, 2], ids=["the-leader", "the-leader-and-the-one-that-took-over"]
)
async def test_when_the_leader_is_cancelled_exactly_one_waiter_takes_over(cache, cancelled) -> None:
    model = Model()
    callers = ["a", "b", "c", "d"]
    tasks = await start(cache, model, *callers)
    assert model.started == ["a"], (
        "the callers did not share one computation; the test proves nothing"
    )

    for task in tasks[:cancelled]:
        await cancel(task)
    assert model.started == callers[: cancelled + 1], "one waiter starts again, and only one"

    model.let_go.set()
    results = await asyncio.gather(*tasks[cancelled:])
    assert [result.value for result in results] == [ANSWER] * len(results)
    assert [result.source for result in results] == ["compute"] + ["shared"] * (len(results) - 1)
    assert model.started == callers[: cancelled + 1]


async def test_a_cancelled_waiter_leaves_the_leader_and_the_other_waiters_alone(cache) -> None:
    model = Model()
    leader, leaves, stays = await start(cache, model, "a", "b", "c")
    await cancel(leaves)
    assert not leader.done() and not stays.done()

    model.let_go.set()
    results = await asyncio.gather(leader, stays)
    assert [(result.value, result.source) for result in results] == [
        (ANSWER, "compute"),
        (ANSWER, "shared"),
    ]
    assert model.started == ["a"]


async def test_when_every_caller_is_cancelled_nothing_is_left_behind(cache) -> None:
    model = Model()
    tasks = await start(cache, model, "a", "b", "c")
    for task in tasks:
        task.cancel()
    ended = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(end) for end in ended] == [asyncio.CancelledError] * 3
    assert model.started == ["a"], "a cancelled waiter started the computation again"

    model.let_go.set()
    [later] = await start(cache, model, "later")
    assert (await later).source == "compute"


async def test_a_failed_computation_fails_every_caller_and_is_not_started_again(cache) -> None:
    """Control: an error of the computation is every caller's answer."""
    model = Model()

    async def refuse():
        await model.answer("a")
        raise RuntimeError("the model is down")

    leader = asyncio.create_task(ask(cache, refuse))
    await settle()
    waiters = await start(cache, model, "b", "c")
    model.let_go.set()
    ended = await asyncio.gather(leader, *waiters, return_exceptions=True)
    assert [(type(end), str(end)) for end in ended] == [(RuntimeError, "the model is down")] * 3
    assert model.started == ["a"]


@pytest.mark.parametrize("ends", ["answered", "failed", "cancelled"])
async def test_a_forced_refresh_waits_for_the_normal_computation_and_then_runs_its_own(
    cache, ends
) -> None:
    """However the normal computation ends, two refreshes behind it share one new computation."""
    model, refreshed = Model(), Model()

    async def normal():
        await model.answer("a")
        if ends == "failed":
            raise RuntimeError("the model is down")
        return "an older answer"

    leader = asyncio.create_task(ask(cache, normal))
    await settle()
    refreshes = await start(cache, refreshed, "b", "c", mode=CacheMode.REFRESH)
    assert refreshed.started == []

    if ends == "cancelled":
        leader.cancel()
    model.let_go.set()
    [end] = await asyncio.gather(leader, return_exceptions=True)
    assert (
        type(end)
        is {"answered": CacheResult, "failed": RuntimeError, "cancelled": asyncio.CancelledError}[
            ends
        ]
    )
    await settle()
    assert refreshed.started == ["b"]

    refreshed.let_go.set()
    results = await asyncio.gather(*refreshes)
    assert [(result.value, result.source) for result in results] == [
        (ANSWER, "compute"),
        (ANSWER, "shared"),
    ]


async def test_a_waiter_reads_an_answer_stored_while_its_leader_was_being_cancelled(cache) -> None:
    model = Model()
    key = (await ask(cache, lambda: asyncio.sleep(0, "an older answer"))).key
    cache.delete(key)

    async def cancelled_as_another_writer_stores_the_answer():
        try:
            return await model.answer("a")
        except asyncio.CancelledError:
            cache.put(key, "stored meanwhile")
            raise

    leader = asyncio.create_task(ask(cache, cancelled_as_another_writer_stores_the_answer))
    await settle()
    waiters = await start(cache, model, "b", "c")
    await cancel(leader)
    results = await asyncio.gather(*waiters)
    assert [(result.value, result.source) for result in results] == [
        ("stored meanwhile", "cache")
    ] * 2
    assert model.started == ["a"]


class _SignallingStore(MemoryStore):
    """Says when a second caller looked for the answer, just before it waits for the first.

    That is the third read: a leader reads before it takes the lead and once more after."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.second_caller = threading.Event()

    def get(self, key: str):
        self.reads += 1
        if self.reads == 3:
            self.second_caller.set()
        return super().get(key)

    def wait_for_the_second_caller(self) -> None:
        assert self.second_caller.wait(5), "the second caller never asked"
        time.sleep(0.1)


async def test_a_thread_waiting_on_a_cancelled_tasks_computation_runs_its_own() -> None:
    store = _SignallingStore()
    cache = CacheService(store)
    model = Model()
    [leader] = await start(cache, model, "a")
    waiter = asyncio.create_task(asyncio.to_thread(ask_in_thread, cache, lambda: ANSWER))
    await asyncio.to_thread(store.wait_for_the_second_caller)
    await cancel(leader)
    result = await asyncio.wait_for(waiter, 5)
    assert (result.value, result.source) == (ANSWER, "compute")
    cache.close()


@pytest.mark.parametrize(
    ("stopped_by", "waiter_gets"),
    [(SystemExit, ANSWER), (RuntimeError, RuntimeError)],
    ids=["exits", "fails"],
)
def test_a_thread_waiting_on_a_leader_that_stops_runs_its_own(stopped_by, waiter_gets) -> None:
    """The threads' side of the same rule, with the computation's own failure as the control."""
    store = _SignallingStore()
    cache = CacheService(store)

    def stop():
        store.wait_for_the_second_caller()
        raise stopped_by("stopped")

    with ThreadPoolExecutor(2) as threads:
        leader = threads.submit(ask_in_thread, cache, stop)
        while store.reads < 2:
            time.sleep(0.001)
        waiter = threads.submit(ask_in_thread, cache, lambda: ANSWER)
        with pytest.raises(stopped_by):
            leader.result(10)
        if waiter_gets is RuntimeError:
            with pytest.raises(RuntimeError, match="stopped"):
                waiter.result(10)
        else:
            assert waiter.result(10).value == ANSWER
    cache.close()
