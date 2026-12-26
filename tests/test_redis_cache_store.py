"""A cache kept in Redis, and the service over it.

fakeredis answers in this process. The tests at the end ask a real server instead: they run when
`HYPERCACHE_TEST_REDIS_URL` names one, and write only under a prefix of their own.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import fakeredis
import pytest
import redis
from pydantic import BaseModel

from hypercache import (
    CacheEntry,
    CacheMode,
    CachePolicy,
    CacheService,
    DiskCacheStore,
    RedisCacheStore,
    cached,
    deserialize_structured_value,
    serialize_structured_value,
)

LIVE_URL = os.getenv("HYPERCACHE_TEST_REDIS_URL", "")
on_a_real_server = pytest.mark.skipif(
    not LIVE_URL, reason="HYPERCACHE_TEST_REDIS_URL names no Redis"
)
pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 25, 10, 3, 7, 123456, tzinfo=timezone.utc)
HUNG = 1.0
AT_ONCE = 0.8


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingRedis(fakeredis.FakeRedis):
    """An in-process Redis that keeps every command it was sent."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list[tuple[Any, ...]] = []

    def execute_command(self, *args: Any, **options: Any) -> Any:
        self.sent.append(args)
        return super().execute_command(*args, **options)

    def names(self) -> set[str]:
        return {str(command[0]).upper() for command in self.sent}


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def client(server: fakeredis.FakeServer) -> RecordingRedis:
    return RecordingRedis(server=server)


def entry(value: Any, **payload: Any) -> CacheEntry:
    return CacheEntry(value=value, created_at=NOW, payload=payload)


def ask(service: CacheService, compute, *, policy: CachePolicy = CachePolicy(), **inputs: Any):
    return service.run(
        instance="Asker",
        operation="ask",
        version="v1",
        inputs=inputs,
        policy=policy,
        compute=compute,
    )


async def aask(
    service: CacheService,
    compute,
    *,
    policy: CachePolicy = CachePolicy(),
    mode: CacheMode = CacheMode.NORMAL,
    **inputs: Any,
):
    return await service.arun(
        instance="Asker",
        operation="ask",
        version="v1",
        inputs=inputs,
        policy=policy,
        compute=compute,
        mode=mode,
    )


async def answer() -> str:
    return "computed"


async def time_with_the_loop(work: Any) -> tuple[Any, float, float]:
    """What `work` gives, the seconds it took, and the longest the event loop stood still."""
    stalls = [0.0]

    async def tick() -> None:
        while True:
            since = time.monotonic()
            await asyncio.sleep(0.005)
            stalls.append(time.monotonic() - since - 0.005)

    ticking = asyncio.create_task(tick())
    since = time.monotonic()
    given = await work
    spent = time.monotonic() - since
    await asyncio.sleep(0.01)
    ticking.cancel()
    return given, spent, max(stalls)


@pytest.mark.parametrize("hmac_key", [None, "a-key", b"a-key"])
@pytest.mark.parametrize("expires_at", [None, NOW + timedelta(hours=1)])
def test_an_entry_reads_back_as_it_was_written(client, hmac_key, expires_at) -> None:
    kept = CacheEntry(
        value={
            "réponse": ["日本 5 kg", 0.1, None, True, {"nested": [[1, 2], []]}],
            "broken": "\ud83d",
        },
        created_at=NOW,
        expires_at=expires_at,
        payload={"instance": "LLM", "operation": "generate"},
    )
    RedisCacheStore(client=client, hmac_key=hmac_key).set("k", kept)

    assert RedisCacheStore(client=client, hmac_key=hmac_key).get("k") == kept


def test_a_client_that_decodes_its_answers_reads_the_same_entries(server) -> None:
    decoding = fakeredis.FakeRedis(server=server, decode_responses=True)
    store = RedisCacheStore(client=decoding, prefix="p", hmac_key="a-key")
    store.set("k", entry("日本"))

    assert store.get("k") == entry("日本")
    assert list(store.items()) == [("k", entry("日本"))]


@pytest.mark.parametrize(
    ("default_ttl", "ttl", "milliseconds"),
    [
        (None, None, None),
        (None, timedelta(seconds=90), 90_000),
        (None, 0.25, 250),
        (None, timedelta(microseconds=1), 1),
        (timedelta(minutes=2), None, 120_000),
        (30, timedelta(seconds=1), 1_000),
    ],
)
def test_a_ttl_is_redis_own_expiry_to_the_millisecond(
    client, default_ttl, ttl, milliseconds
) -> None:
    RedisCacheStore(client=client, default_ttl=default_ttl).set("k", entry("v"), ttl)

    (_set, _key, _value, *expiry) = client.sent[-1]
    assert expiry == ([] if milliseconds is None else ["PX", milliseconds])


@pytest.mark.parametrize("ttl", [0, -1, timedelta(0), timedelta(seconds=-5)])
def test_a_ttl_already_over_removes_the_entry(client, ttl) -> None:
    store = RedisCacheStore(client=client, default_ttl=60)
    store.set("k", entry("old"))
    store.set("k", entry("new"), ttl)

    assert store.get("k") is None
    assert client.dbsize() == 0


@pytest.mark.parametrize(
    "value", [("a", "tuple"), {1: "an int key"}, float("nan"), {"when": NOW}, b"bytes"]
)
def test_a_value_json_would_change_is_answered_and_not_kept(client, value) -> None:
    service = CacheService.redis(client=client)

    assert ask(service, lambda: value).value is value
    assert client.dbsize() == 0


def test_a_codec_keeps_the_values_json_would_change(client) -> None:
    store = RedisCacheStore(
        client=client,
        serializer=serialize_structured_value,
        deserializer=deserialize_structured_value,
    )
    value = {"when": NOW, 1: ("a", "tuple"), "bytes": b"\x00\xff"}
    store.set("k", entry(value))

    assert store.get("k").value == value


@pytest.fixture(params=["disk", "redis", "signed redis"])
def reopen(request, tmp_path, server):
    """Opens one more CacheService over the same kept entries, as a second process would."""
    return {
        "disk": lambda: CacheService(DiskCacheStore(tmp_path)),
        "redis": lambda: CacheService.redis(client=fakeredis.FakeRedis(server=server)),
        "signed redis": lambda: CacheService.redis(
            client=fakeredis.FakeRedis(server=server), hmac_key="a-key"
        ),
    }[request.param]


def test_a_second_process_is_answered_from_the_first_ones_work(reopen) -> None:
    assert ask(reopen(), lambda: "computed", question="a").source == "compute"
    kept = ask(reopen(), pytest.fail, question="a")

    assert (kept.value, kept.source) == ("computed", "cache")


def test_an_entry_past_its_ttl_is_asked_again(reopen, clock) -> None:
    policy = CachePolicy(ttl=timedelta(seconds=60))
    ask(reopen(), lambda: "first", policy=policy)
    clock.advance(timedelta(seconds=59))
    assert ask(reopen(), pytest.fail, policy=policy).value == "first"
    clock.advance(timedelta(seconds=2))

    assert ask(reopen(), lambda: "second", policy=policy).value == "second"


def test_a_stale_entry_is_served_while_a_new_one_is_computed(reopen) -> None:
    policy = CachePolicy(
        ttl=timedelta(minutes=1), stale=timedelta(milliseconds=20), refresh_in_background=True
    )
    service, refreshed = reopen(), threading.Event()
    ask(service, lambda: "first", policy=policy)
    time.sleep(0.03)

    def refresh() -> str:
        refreshed.set()
        return "second"

    served = ask(service, refresh, policy=policy)
    assert (served.value, served.is_stale, served.is_refreshing) == ("first", True, True)
    assert refreshed.wait(5)
    fresh = CachePolicy()
    deadline = time.monotonic() + 5
    while ask(reopen(), pytest.fail, policy=fresh).value != "second":
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_deleting_by_key_by_match_and_by_expiry(reopen) -> None:
    service = reopen()
    long_gone = datetime.now(timezone.utc) - timedelta(seconds=1)
    for name in ("a", "b", "c"):
        service.put(name, name, payload={"operation": "embed" if name == "b" else "ask"})
    service._store.set("d", CacheEntry(value="d", created_at=NOW, expires_at=long_gone))

    assert service.delete_expired() == 1
    assert service.delete_matching(operation="embed") == 1
    service.delete("a")
    assert [service.get(name) for name in ("a", "b", "c", "d")] == [None, None, "c", None]
    service.clear()
    assert list(service._store.items()) == []


def test_callers_missing_one_key_at_once_share_one_computation(reopen) -> None:
    service, computed, together = reopen(), [], threading.Barrier(8)

    def compute() -> str:
        computed.append(1)
        time.sleep(0.05)
        return "answer"

    def call(_: int) -> str:
        together.wait(5)
        return ask(service, compute).value

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(call, range(8))) == ["answer"] * 8
    assert computed == [1]


class Color(Enum):
    RED = "red"


class Item(BaseModel):
    name: str
    weight: float
    color: Color = Color.RED


@dataclass(frozen=True)
class Page:
    number: int
    items: tuple[Item, ...]
    read_at: datetime


class Reader:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.edition = "2026"
        self.reads = 0

    def cache_key_config(self) -> dict[str, str]:
        return {"edition": self.edition}

    @cached(config=cache_key_config, structured=True)
    def read(self, document: str) -> list[list[Page]]:
        self.reads += 1
        return [[Page(number=1, items=(Item(name=document, weight=2.5),), read_at=NOW)], []]


def test_structured_values_come_back_as_their_own_classes(reopen) -> None:
    first, second = Reader(reopen()), Reader(reopen())
    computed = first.read("日本")

    assert second.read("日本") == computed
    assert isinstance(second.read("日本")[0][0].items[0], Item)
    assert (first.reads, second.reads) == (1, 0)


def forge_values(ran) -> dict[str, Any]:
    """Kept values that name a callable of another kind; naming a process would write `ran`."""
    command = ["touch", str(ran)]
    a_page = {"number": 1, "items": [], "read_at": None}
    return {
        "enum names a process": {
            "__hypercache__": "enum:v1",
            "type": "subprocess:Popen",
            "data": command,
        },
        "structured names a process": {
            "__hypercache__": "structured:v1",
            "kind": "dataclass",
            "type": "subprocess:Popen",
            "data": command,
        },
        "enum names a builtin": {
            "__hypercache__": "enum:v1",
            "type": "builtins:bytearray",
            "data": 5,
        },
        "enum names a dataclass": {
            "__hypercache__": "enum:v1",
            "type": f"{__name__}:Page",
            "data": a_page,
        },
        "structured names an enum": {
            "__hypercache__": "structured:v1",
            "kind": "pydantic",
            "type": f"{__name__}:Color",
            "data": "red",
        },
        "deep inside": [
            {
                "a": {
                    "__hypercache__": "tuple:v1",
                    "data": [
                        {"__hypercache__": "enum:v1", "type": "subprocess:Popen", "data": command},
                    ],
                }
            }
        ],
    }


FORGERIES = list(forge_values(""))


@pytest.mark.parametrize("forgery", FORGERIES)
def test_a_kept_value_calls_nothing_but_an_enum_a_dataclass_or_a_model(tmp_path, forgery) -> None:
    with pytest.raises(TypeError, match="cannot be rebuilt"):
        deserialize_structured_value(forge_values(tmp_path / "ran")[forgery])
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("forgery", FORGERIES)
def test_a_forged_entry_on_an_unsigned_server_runs_nothing_and_is_computed_again(
    client, tmp_path, forgery
) -> None:
    forged = json.dumps(
        {
            "v": 1,
            "created_at": NOW.isoformat(),
            "expires_at": None,
            "payload": {},
            "value": forge_values(tmp_path / "ran")[forgery],
        }
    )
    decoding = RedisCacheStore(client=client, prefix="p", deserializer=deserialize_structured_value)
    for key in ("p:read", "p:scanned"):
        client.set(key, forged)
    assert decoding.get("read") is None
    assert list(decoding.items()) == []
    assert client.dbsize() == 0

    reader = Reader(CacheService.redis(client=client, prefix="p"))
    client.set(f"p:{Reader.read.key_for(reader, 'a')}", forged)
    computed = reader.read("a")
    assert reader.reads == 1
    assert reader.read("a") == computed
    assert reader.reads == 1
    assert not (tmp_path / "ran").exists()


class Stops:
    """What a class's own code raises as a kept value is rebuilt."""

    raised: type[BaseException] = SystemExit


@dataclass
class StopsAsItIsBuilt:
    name: str

    def __post_init__(self) -> None:
        raise Stops.raised("stop")


class StopsOnAnUnknownMember(Enum):
    KNOWN = "known"

    @classmethod
    def _missing_(cls, value: object) -> None:
        raise Stops.raised("stop")


@pytest.fixture(params=["a module as it loads", "a dataclass", "an enum", "deep inside"])
def stopping(request, tmp_path, monkeypatch) -> dict[str, Any]:
    """A kept value whose rebuilding raises `Stops.raised`, as a `__main__` that exits."""
    name = f"stops_{uuid.uuid4().hex}"
    (tmp_path / f"{name}.py").write_text(
        f"from {__name__} import Stops\nraise Stops.raised('stop')\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    as_it_loads = {"__hypercache__": "enum:v1", "type": f"{name}:X", "data": 1}
    return {
        "a module as it loads": as_it_loads,
        "a dataclass": {
            "__hypercache__": "structured:v1",
            "kind": "dataclass",
            "type": f"{__name__}:StopsAsItIsBuilt",
            "data": {"name": "a"},
        },
        "an enum": {
            "__hypercache__": "enum:v1",
            "type": f"{__name__}:StopsOnAnUnknownMember",
            "data": "unknown",
        },
        "deep inside": [{"a": {"__hypercache__": "tuple:v1", "data": [as_it_loads]}}],
    }[request.param]


async def test_a_forged_entry_whose_class_exits_is_refused_evicted_and_logged(
    client, caplog, stopping
) -> None:
    forged = json.dumps(
        {
            "v": 1,
            "created_at": NOW.isoformat(),
            "expires_at": None,
            "payload": {},
            "value": stopping,
        }
    )
    client.set("p:read", forged)
    assert (
        RedisCacheStore(client=client, prefix="p", deserializer=deserialize_structured_value).get(
            "read"
        )
        is None
    )
    assert client.dbsize() == 0
    assert "p:read" in caplog.text

    service, computed = CacheService.redis(client=client, prefix="p"), []

    async def compute() -> str:
        computed.append(1)
        return "computed"

    async def ask_structured() -> str:
        return (
            await service.arun(
                instance="Asker",
                operation="ask",
                version="v1",
                inputs={},
                policy=CachePolicy(),
                compute=compute,
                serialize=serialize_structured_value,
                deserialize=deserialize_structured_value,
            )
        ).value

    key = (await aask(service, answer)).key
    client.set(f"p:{key}", forged)
    caplog.clear()
    assert await ask_structured() == "computed"
    assert key in caplog.text
    assert await ask_structured() == "computed"
    assert computed == [1]


@pytest.mark.parametrize("raised", [KeyboardInterrupt, asyncio.CancelledError])
def test_a_stop_meant_for_the_reader_still_reaches_it(monkeypatch, stopping, raised) -> None:
    monkeypatch.setattr(Stops, "raised", raised)
    with pytest.raises(raised):
        deserialize_structured_value(stopping)


@pytest.mark.parametrize(
    ("prefix", "neighbour"),
    [
        ("app:dev:llm:", "app:prod:llm:"),
        ("app:dev", "app:dev2:"),
        ("a*:", "ab:"),
        ("[ab]:", "a:"),
        ("a?:", "ab:"),
    ],
)
def test_clearing_one_prefix_leaves_its_neighbours(client, prefix, neighbour) -> None:
    ours, theirs = (RedisCacheStore(client=client, prefix=each) for each in (prefix, neighbour))
    for number in range(1_200):
        ours.set(str(number), entry(number))
    theirs.set("1", entry("theirs"))
    client.set("a plain key", "of another application")
    assert len(dict(ours.items())) == 1_200
    client.sent.clear()

    ours.clear()

    assert list(ours.items()) == []
    assert dict(theirs.items()) == {"1": entry("theirs")}
    assert client.get("a plain key") == b"of another application"
    assert client.names() <= {"SCAN", "UNLINK", "MGET", "GET"}
    assert max(len(command) - 1 for command in client.sent if command[0] == "UNLINK") == 500


def test_without_a_prefix_nobody_elses_keys_are_touched(client) -> None:
    client.set("session:1", "of another application")
    store = RedisCacheStore(client=client, prefix="")
    store.set("ours", entry("v"))

    with pytest.raises(ValueError, match="prefix"):
        store.clear()
    assert dict(store.items()) == {"ours": entry("v")}
    assert client.get("session:1") == b"of another application"


def edit(raw: bytes, **changes: Any) -> bytes:
    return json.dumps({**json.loads(raw), **changes}).encode()


@pytest.mark.parametrize(
    "spoil",
    [
        lambda raw: raw[: len(raw) // 2],
        lambda raw: b"",
        lambda raw: b"\xff\xfe\x00not json",
        lambda raw: b"[" * 200_000,
        lambda raw: b"[1, 2]",
        lambda raw: b"{}",
        lambda raw: edit(raw, v=2),
        lambda raw: edit(raw, created_at="yesterday"),
        lambda raw: edit(raw, created_at="2026-12-25T10:03:07"),
        lambda raw: edit(raw, payload=None),
        lambda raw: b"hc1:" + b"0" * 64 + b":" + raw,
    ],
)
def test_an_unreadable_entry_is_a_miss_and_is_evicted(client, caplog, spoil) -> None:
    store = RedisCacheStore(client=client, prefix="p")
    for key in ("spoiled", "scanned", "kept"):
        store.set(key, entry("v"))
    for key in ("spoiled", "scanned"):
        client.set(f"p:{key}", spoil(client.get(f"p:{key}")))

    assert store.get("spoiled") is None
    assert "p:spoiled" in caplog.text
    assert all(record.exc_info for record in caplog.records)
    assert dict(store.items()) == {"kept": entry("v")}
    assert client.keys() == [b"p:kept"]


def flip_last(raw: bytes) -> bytes:
    return raw[:-3] + bytes([raw[-3] ^ 1]) + raw[-2:]


@pytest.mark.parametrize(
    "forge",
    [
        flip_last,
        lambda raw: raw.replace(b"5 kg", b"50 kg"),
        lambda raw: raw[:10] + (b"0" if raw[10:11] != b"0" else b"1") + raw[11:],
        lambda raw: raw[69:],
        lambda raw: b"hc2:" + raw[4:],
        lambda raw: raw[:68] + b";" + raw[69:],
        lambda raw: raw[:40],
    ],
)
def test_a_signed_entry_somebody_changed_is_never_served(client, forge) -> None:
    store = RedisCacheStore(client=client, prefix="p", hmac_key="a-key")
    store.set("k", entry("5 kg"))
    signed = client.get("p:k")
    assert forge(signed) != signed
    client.set("p:k", forge(signed))

    assert store.get("k") is None
    assert client.get("p:k") is None


def test_a_signature_holds_for_its_own_key_and_secret_only(client) -> None:
    store = RedisCacheStore(client=client, prefix="p", hmac_key="a-key")
    store.set("a", entry("the answer to a"))
    client.copy("p:a", "p:b")
    client.copy("p:a", "other:a")

    assert store.get("b") is None
    assert RedisCacheStore(client=client, prefix="other", hmac_key="a-key").get("a") is None
    assert store.get("a") == entry("the answer to a")
    assert RedisCacheStore(client=client, prefix="p", hmac_key="another-key").get("a") is None


@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        ({}, "exactly one"),
        ({"url": "redis://cache", "client": object()}, "exactly one"),
        ({"client": object(), "password": "p"}, "password"),
        ({"url": "redis://cache", "hmac_key": ""}, "hmac_key is empty"),
    ],
)
def test_options_that_would_be_ignored_are_refused(options, refusal) -> None:
    with pytest.raises(ValueError, match=refusal):
        RedisCacheStore(**options)


@pytest.fixture
def opened(monkeypatch, server) -> list[tuple[str, dict[str, Any]]]:
    """Every `redis.Redis.from_url` call; each one answers from this test's server."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def open_fake(url: str, **options: Any) -> fakeredis.FakeRedis:
        calls.append((url, options))
        time.sleep(0.01)
        return fakeredis.FakeRedis(server=server)

    monkeypatch.setattr(redis.Redis, "from_url", open_fake)
    return calls


def test_a_store_connects_once_and_only_when_it_is_used(opened) -> None:
    store = RedisCacheStore("rediss://cache:6380/1", ssl_ca_certs="/ca.pem", socket_timeout=0.5)
    store.close()
    assert opened == []

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(store.get, "abcdefgh")) == [None] * 8
    options = {"socket_connect_timeout": 1.0, "socket_timeout": 0.5, "ssl_ca_certs": "/ca.pem"}
    assert opened == [("rediss://cache:6380/1", options)]


def test_a_client_passed_in_stays_open(client, monkeypatch) -> None:
    monkeypatch.setattr(
        client, "close", lambda: pytest.fail("the store closed a client it was lent")
    )
    service = CacheService.redis(client=client)
    ask(service, lambda: "v")
    service.close()

    assert client.ping()


def test_without_redis_installed_the_refusal_says_what_to_install(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ImportError, match=r"hypercache\[redis\]"):
        RedisCacheStore("redis://cache").get("k")


@pytest.mark.parametrize(
    "failure", [redis.ConnectionError("refused"), redis.TimeoutError("no answer")]
)
async def test_an_outage_costs_the_cache_and_never_the_answer(client, monkeypatch, failure) -> None:
    def fail(*_args: Any, **_options: Any) -> None:
        raise failure

    service = CacheService.redis(client=client, outage_cooldown_seconds=0.1)
    ask(service, lambda: "kept", question="a")
    monkeypatch.setattr(client, "execute_command", fail)

    assert ask(service, lambda: "computed", question="a").value == "computed"
    assert (await aask(service, answer, question="a")).value == "computed"
    assert service.get("a") is None
    service.delete("a")
    monkeypatch.undo()
    time.sleep(0.15)
    assert ask(service, pytest.fail, question="a").value == "kept"


def test_a_server_that_never_answers_is_given_up_on_at_the_timeout() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        store = RedisCacheStore(f"redis://127.0.0.1:{silent.getsockname()[1]}", socket_timeout=0.1)
        since = time.monotonic()
        with pytest.raises(redis.TimeoutError):
            store.get("k")
        assert 0.1 <= time.monotonic() - since < 1


class SilentServer:
    """A server that takes every connection and never answers, as a paused Redis does."""

    def __init__(self, listening: socket.socket) -> None:
        self.listening = listening
        self.url = f"redis://127.0.0.1:{listening.getsockname()[1]}"
        self.taken: list[socket.socket] = []

    def count_connections(self) -> int:
        self.listening.setblocking(False)
        while True:
            try:
                self.taken.append(self.listening.accept()[0])
            except BlockingIOError:
                return len(self.taken)


@pytest.fixture
def silent():
    with socket.create_server(("127.0.0.1", 0), backlog=128) as listening:
        server = SilentServer(listening)
        yield server
        for connection in server.taken:
            connection.close()


async def test_a_hung_server_costs_concurrent_callers_one_timeout_and_the_event_loop_nothing(
    silent,
) -> None:
    service = CacheService.redis(silent.url, socket_timeout=HUNG)

    first, spent, stalled = await time_with_the_loop(
        asyncio.gather(*(aask(service, answer, question=number) for number in range(5)))
    )
    assert [each.value for each in first] == ["computed"] * 5
    assert HUNG <= spent < 2 * HUNG
    assert stalled < AT_ONCE
    asked = silent.count_connections()

    following, spent, stalled = await time_with_the_loop(
        asyncio.gather(*(aask(service, answer, question=number) for number in range(4)))
    )
    assert [each.value for each in following] == ["computed"] * 4
    assert max(spent, stalled) < AT_ONCE
    assert silent.count_connections() == asked


async def test_after_the_cooldown_one_caller_asks_a_hung_server_and_the_others_do_not_wait(
    silent,
) -> None:
    client = redis.Redis.from_url(silent.url, socket_timeout=HUNG)
    await aask(
        CacheService.redis(client=client, outage_cooldown_seconds=0.05), answer, question="trips it"
    )
    asked = silent.count_connections()
    await asyncio.sleep(0.1)
    service = CacheService.redis(client=client)

    async def time_one(number: int) -> float:
        since = time.monotonic()
        await aask(service, answer, question=number)
        return time.monotonic() - since

    spent, _, stalled = await time_with_the_loop(
        asyncio.gather(*(time_one(number) for number in range(5)))
    )
    *others, prober = sorted(spent)
    assert max(*others, stalled) < AT_ONCE
    assert HUNG <= prober < 2 * HUNG
    assert silent.count_connections() == asked + 1


class FailingRedis(RecordingRedis):
    """An in-process Redis that raises `failure` if set, and takes `seconds` over each command."""

    failure: Exception | None = None
    seconds = 0.0
    begun: tuple[str, ...] = ()

    def execute_command(self, *args: Any, **options: Any) -> Any:
        self.begun += (args[0],)
        time.sleep(self.seconds)
        if self.failure is not None:
            raise self.failure
        return super().execute_command(*args, **options)


@pytest.fixture
def failing(server) -> FailingRedis:
    return FailingRedis(server=server)


def test_stores_over_one_client_share_its_outage_and_its_recovery(failing, server, clock) -> None:
    llm, pages = (
        RedisCacheStore(client=failing, prefix=kind, outage_cooldown_seconds=15)
        for kind in ("llm", "pages")
    )
    elsewhere = RedisCacheStore(client=fakeredis.FakeRedis(server=server), prefix="pages")
    pages.set("k", entry("v"))
    failing.failure = redis.TimeoutError("no answer")
    failing.begun = ()
    with pytest.raises(redis.TimeoutError):
        llm.get("k")

    for refused in (
        lambda: pages.get("k"),
        lambda: pages.set("k", entry("v")),
        lambda: pages.delete("k"),
        pages.clear,
        lambda: list(pages.items()),
    ):
        with pytest.raises(ConnectionError, match="asked again in"):
            refused()
        clock.advance(timedelta(seconds=2))
    assert failing.begun == ("GET",)
    assert elsewhere.get("k") == entry("v")

    failing.failure = None
    clock.advance(timedelta(seconds=6))
    assert pages.get("k") == entry("v")
    assert llm.get("k") is None


def test_one_thread_of_many_asks_a_server_whose_cooldown_is_over(failing) -> None:
    failing.failure = redis.ConnectionError("refused")
    with pytest.raises(redis.ConnectionError):
        RedisCacheStore(client=failing, outage_cooldown_seconds=0.05).get("k")
    time.sleep(0.1)
    failing.begun = ()
    store, together = RedisCacheStore(client=failing), threading.Barrier(16)

    def read(_: int) -> str:
        together.wait(5)
        with pytest.raises((redis.ConnectionError, ConnectionError)) as refused:
            store.get("k")
        return type(refused.value).__module__

    with ThreadPoolExecutor(16) as pool:
        assert sorted(pool.map(read, range(16))) == ["hypercache.redis_store"] * 15 + [
            "redis.exceptions"
        ]
    assert failing.begun == ("GET",)


def test_a_server_that_answers_with_an_error_is_not_out(failing) -> None:
    store = RedisCacheStore(client=failing, outage_cooldown_seconds=0.1)
    store.set("k", entry("v"))
    failing.failure = redis.ResponseError("OOM command not allowed when used memory > 'maxmemory'")
    with pytest.raises(redis.ResponseError):
        store.set("another", entry("v"))
    failing.failure = None
    assert store.get("k") == entry("v")

    failing.failure = redis.TimeoutError("no answer")
    with pytest.raises(redis.TimeoutError):
        store.get("k")
    failing.failure = None
    time.sleep(0.15)
    with pytest.raises(TypeError):
        store.set("unkept", entry(("a", "tuple")))
    assert store.get("k") == entry("v")


async def test_a_slow_server_never_holds_the_event_loop(failing) -> None:
    service = CacheService.redis(client=failing)
    policy = CachePolicy(stale=timedelta(milliseconds=1), refresh_in_background=True)
    failing.seconds = HUNG

    async def miss_hit_refresh_and_evict() -> list[str]:
        sources = [(await aask(service, answer, policy=policy)).source]
        await asyncio.sleep(0.01)
        sources.append((await aask(service, answer, policy=policy)).source)
        await asyncio.gather(*service._refresh_tasks)
        service.delete("another key")
        return sources

    sources, _, stalled = await time_with_the_loop(miss_hit_refresh_and_evict())
    assert sources == ["compute", "cache"]
    assert stalled < AT_ONCE


async def test_a_caller_stopped_while_its_answer_is_kept_leaves_the_answer_to_those_waiting(
    failing,
) -> None:
    service, computed = CacheService.redis(client=failing), []

    async def compute() -> str:
        computed.append(1)
        await asyncio.sleep(0.05)
        failing.seconds = 0.3
        return "answer"

    leader = asyncio.create_task(aask(service, compute))
    while not computed:
        await asyncio.sleep(0.001)
    waiter = asyncio.create_task(aask(service, compute))
    while "SET" not in failing.begun:
        await asyncio.sleep(0.001)
    leader.cancel()

    with pytest.raises(asyncio.CancelledError):
        await leader
    assert (await waiter).value == "answer"
    failing.seconds = 0.0
    assert (await aask(service, compute)).source == "cache"
    assert computed == [1]


class SlowToEvict(RecordingRedis):
    """An in-process Redis whose UNLINK waits for `let_go`, as behind a busy thread."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.let_go = threading.Event()

    def execute_command(self, *args: Any, **options: Any) -> Any:
        if args[0] == "UNLINK":
            self.let_go.wait(5)
        return super().execute_command(*args, **options)


async def renew() -> str:
    return "new"


CALLS_AFTER_AN_EVICTION = {
    "a cached call": lambda service, key: aask(service, renew),
    "a cached call in another thread": lambda service, key: asyncio.to_thread(
        ask, service, lambda: "new"
    ),
    "a synchronous cached call": lambda service, key: asyncio.sleep(0, ask(service, lambda: "new")),
    "a forced refresh": lambda service, key: aask(service, renew, mode=CacheMode.REFRESH),
    "a write": lambda service, key: asyncio.sleep(0, service.put(key, "new")),
}


@pytest.mark.parametrize("call", CALLS_AFTER_AN_EVICTION)
async def test_a_call_after_an_eviction_never_meets_the_evicted_value_nor_loses_its_own(
    server, call
) -> None:
    client = SlowToEvict(server=server)
    service = CacheService.redis(client=client)
    key = (await aask(service, answer)).key
    service.delete(key)
    threading.Timer(0.05, client.let_go.set).start()
    given = await CALLS_AFTER_AN_EVICTION[call](service, key)

    assert getattr(given, "value", given) in ("new", None)
    while "UNLINK" not in client.names():
        await asyncio.sleep(0.001)
    assert service.get(key) == "new"


@pytest.mark.parametrize("read", ["get", "get_entry"])
async def test_a_read_after_an_eviction_finds_nothing_and_another_key_never_waits(
    server, read
) -> None:
    client = SlowToEvict(server=server)
    service = CacheService.redis(client=client)
    service.put("evicted", "old")
    service.put("kept", "v")
    service.delete("evicted")
    assert service.get("kept") == "v"
    assert "UNLINK" not in client.names()

    threading.Timer(0.05, client.let_go.set).start()
    assert getattr(service, read)("evicted") is None


async def test_reads_queued_ahead_of_their_evictions_never_fill_the_threads_waiting_for_them(
    failing,
) -> None:
    service = CacheService.redis(client=failing)
    kept = await asyncio.gather(*(aask(service, answer, question=number) for number in range(100)))
    failing.seconds = 0.005

    queued = [asyncio.create_task(aask(service, renew, question=number)) for number in range(100)]
    await asyncio.sleep(0)
    for each in kept * 2:
        service.delete(each.key)
    asked = asyncio.gather(*(aask(service, renew, question=number) for number in range(100)))

    assert [each.value for each in await asyncio.wait_for(asked, 10)] == ["new"] * 100
    await asyncio.gather(*queued)
    assert [service.get(each.key) for each in kept] == ["new"] * 100


@pytest.mark.parametrize("running", [True, False], ids=["on the event loop", "off it"])
def test_an_eviction_a_backend_refuses_is_logged_and_never_raised(
    failing, tmp_path, caplog, running
) -> None:
    class FullDisk(DiskCacheStore):
        def delete(self, key: str) -> None:
            raise OSError("database or disk is full")

    async def evict(service: CacheService) -> None:
        service.delete("k")
        while "Failed to evict" not in caplog.text:
            await asyncio.sleep(0.001)

    failing.failure = redis.ConnectionError("refused")
    for store in (RedisCacheStore(client=failing), FullDisk(tmp_path)):
        caplog.clear()
        service = CacheService(store)
        if running:
            asyncio.run(asyncio.wait_for(evict(service), 5))
        else:
            service.delete("k")
        assert [
            (record.levelname, bool(record.exc_info))
            for record in caplog.records
            if "evict" in record.message
        ] == [("WARNING", True)]


@pytest.fixture
def live_prefix():
    prefix = f"hypercache-test:{uuid.uuid4().hex}:"
    yield prefix
    RedisCacheStore(LIVE_URL, prefix=prefix).clear()


@on_a_real_server
def test_live_a_second_connection_reads_what_the_first_wrote(live_prefix) -> None:
    first, second = (
        CacheService.redis(LIVE_URL, prefix=live_prefix, hmac_key="a-key") for _ in range(2)
    )
    computed = Reader(first).read("日本")
    first.close()

    reader = Reader(second)
    assert reader.read("日本") == computed
    assert reader.reads == 0
    second.close()


@on_a_real_server
def test_live_redis_itself_expires_an_entry(live_prefix) -> None:
    store = RedisCacheStore(LIVE_URL, prefix=live_prefix)
    probe = redis.Redis.from_url(LIVE_URL)
    store.set("short", entry("v"), 2)
    store.set("long", entry("v"))
    assert 0 < probe.pttl(f"{live_prefix}short") <= 2_000
    assert probe.pttl(f"{live_prefix}long") == -1
    time.sleep(2.05)

    assert probe.exists(f"{live_prefix}short") == 0
    assert (store.get("short"), store.get("long")) == (None, entry("v"))


@on_a_real_server
def test_live_clear_removes_1500_keys_and_no_neighbour(live_prefix) -> None:
    probe = redis.Redis.from_url(LIVE_URL)
    ours, theirs = (
        RedisCacheStore(LIVE_URL, prefix=f"{live_prefix}{name}:") for name in ("llm", "llm*")
    )
    for number in range(1_500):
        ours.set(str(number), entry(number))
    theirs.set("1", entry("theirs"))
    assert dict(ours.items()) == {str(number): entry(number) for number in range(1_500)}
    before = probe.info("commandstats")

    ours.clear()

    after = probe.info("commandstats")
    assert list(ours.items()) == []
    assert dict(theirs.items()) == {"1": entry("theirs")}
    calls = {name: after[name]["calls"] - before.get(name, {"calls": 0})["calls"] for name in after}
    assert calls["cmdstat_unlink"] == 3
    assert not {"cmdstat_keys", "cmdstat_flushdb", "cmdstat_flushall"} & {
        name for name, count in calls.items() if count
    }


@on_a_real_server
def test_live_threads_read_and_write_one_store(live_prefix) -> None:
    store = RedisCacheStore(LIVE_URL, prefix=live_prefix, hmac_key="a-key")

    def write_and_read(number: int) -> bool:
        store.set(str(number % 50), entry([number % 50] * 100))
        return store.get(str(number % 50)) == entry([number % 50] * 100)

    with ThreadPoolExecutor(16) as pool:
        assert all(pool.map(write_and_read, range(2_000)))
    assert len(dict(store.items())) == 50
    store.close()


@on_a_real_server
@pytest.mark.parametrize("address", ["refused", "silent"])
def test_live_an_unreachable_server_costs_about_a_second_a_command(address) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listening:
        port = listening.getsockname()[1]
        if address == "refused":
            listening.close()
        service = CacheService.redis(f"redis://127.0.0.1:{port}")
        since = time.monotonic()
        assert ask(service, lambda: "computed").value == "computed"
        spent = time.monotonic() - since
        since = time.monotonic()
        assert ask(service, lambda: "computed").value == "computed"
        assert time.monotonic() - since < AT_ONCE
    assert spent < (0.5 if address == "refused" else 1.5)


@on_a_real_server
async def test_live_a_paused_server_never_holds_the_event_loop_and_is_used_again_once_it_answers(
    live_prefix,
) -> None:
    service = CacheService.redis(
        LIVE_URL, prefix=live_prefix, socket_timeout=HUNG, outage_cooldown_seconds=1.0
    )
    pauser = redis.Redis.from_url(LIVE_URL)
    await aask(service, answer, question="kept")
    pauser.client_pause(2_000)

    values, spent, stalled = await time_with_the_loop(
        asyncio.gather(*(aask(service, answer, question=number) for number in range(5)))
    )
    assert [each.value for each in values] == ["computed"] * 5
    assert spent < 2 * HUNG
    assert stalled < AT_ONCE
    _, spent, _ = await time_with_the_loop(
        asyncio.gather(*(aask(service, answer, question=n) for n in range(4)))
    )
    assert spent < AT_ONCE

    await asyncio.sleep(1.5)
    assert (await aask(service, answer, question="kept")).source == "cache"
