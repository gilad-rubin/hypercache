# hypercache

Explicit, persistent caching for expensive Python functions and methods.

## What it does

- Caches expensive calls (API calls, embeddings, LLM generations)
- Works with sync and async methods
- Persists across restarts (on disk, or in Redis or Valkey shared by many processes; the `CacheStore` protocol takes other backends)
- Normalizes non-hashable inputs (dicts, Pydantic models, dataclasses, bytes)
- Supports TTL, stale windows, and background refresh

## Why not `functools.lru_cache` or `cachetools`

| | lru_cache | cachetools | hypercache |
|---|---|---|---|
| Async support | No | No | Yes |
| Persistent storage | No | No | Yes |
| Non-hashable inputs | No | No | Yes (normalize) |
| Instance state in key | N/A | Manual | `config=` |
| TTL / stale / refresh | No | TTL only | Yes |

## Install

```bash
pip install hypercache
```

## Basic usage

Decorate a method, and a repeated call with the same inputs returns the stored result:

```python
from __future__ import annotations

import asyncio
from datetime import timedelta
from hypercache import CachePolicy, CacheService, MemoryStore, cached


async def call_embedding_api(text: str) -> dict:
    # Stand-in for your provider's client.
    print(f"calling the API for {text!r}")
    return {"vector": [0.1, 0.2, 0.3]}


def _embedder_config(self) -> dict:
    return {"model": self.model, "dimensions": self.dimensions}


class Embedder:
    cache: CacheService | None

    def __init__(self, model: str = "text-embedding-3-large", dimensions: int = 1536):
        self.cache = CacheService(MemoryStore(max_entries=512))
        self.model = model
        self.dimensions = dimensions

    @cached(
        policy=CachePolicy(
            ttl=timedelta(hours=6),
            stale=timedelta(minutes=30),
            refresh_in_background=True,
        ),
        config=_embedder_config,
    )
    async def embed(self, text: str) -> dict:
        return await call_embedding_api(text)


async def main() -> None:
    embedder = Embedder()
    print(await embedder.embed("hello"))  # computes
    print(await embedder.embed("hello"))  # cache hit


asyncio.run(main())
```

The API is called once, and both calls print the same result:

```text
calling the API for 'hello'
{'vector': [0.1, 0.2, 0.3]}
{'vector': [0.1, 0.2, 0.3]}
```

- **Inputs** are auto-captured from the function signature. No duplicate parameter lists.
- **`config=`** explicitly declares which instance state affects the cache key. No hidden method lookups.
  Without it, two instances of the same class produce **identical** keys — see [Two instances, one cache](https://github.com/gilad-rubin/hypercache/blob/main/docs/design.md#two-instances-one-cache-why-config-is-load-bearing).
- **`version=`** defaults to `"v1"` and lets you invalidate all cached values when the implementation changes.
- **`policy=`** defaults to `CachePolicy()` when you do not need TTL or stale behavior.

## Documentation

- [Quickstart](https://github.com/gilad-rubin/hypercache/blob/main/docs/quickstart.md)
- [Eval loops](https://github.com/gilad-rubin/hypercache/blob/main/docs/eval-loops.md) — make iterative AI-pipeline evaluation affordable: change one parameter, recompute only the affected calls
- [Design decisions](https://github.com/gilad-rubin/hypercache/blob/main/docs/design.md)
- [API reference](https://github.com/gilad-rubin/hypercache/blob/main/docs/api.md)

## Observe cache telemetry

Any library can observe cache decisions by installing a scoped callback:

```python
from hypercache import CachePolicy, CacheService, MemoryStore, observe_cache

cache = CacheService(MemoryStore())
events = []

with observe_cache(events.append):
    cache.run(
        instance="demo",
        operation="embed",
        version="embed:v1",
        inputs={"text": "hello"},
        policy=CachePolicy(),
        compute=lambda: {"vector": [1, 2, 3]},
    )

event = events[0]
assert event.hit is False
assert event.operation == "embed"
```

The observer is task-local via ``ContextVar``, so nested async calls stay scoped to
the current request or workflow run.

Each `CacheTelemetry` event carries `hit`, `stale`, `wrote`, `shared`, and `mode` alongside
`instance` and `operation` — enough to tell a miss from a hit from a stale-but-served
read. `shared=True` means the caller joined an in-process single-flight computation
instead of running the expensive function itself. A miss followed by a hit on the same
key looks like this:

```python
from __future__ import annotations

from datetime import timedelta
from hypercache import CachePolicy, CacheService, MemoryStore, cached, observe_cache


def _cfg(self) -> dict:
    return {"model": self.model}


class Embedder:
    cache: CacheService | None

    def __init__(self):
        self.cache = CacheService(MemoryStore())
        self.model = "text-embedding-3-large"

    @cached(config=_cfg, policy=CachePolicy(ttl=timedelta(hours=1)))
    def embed(self, text: str) -> dict:
        return {"vector": [1, 2, 3], "text": text}


embedder = Embedder()
events = []
with observe_cache(events.append):
    embedder.embed("hello")   # miss: computes and writes
    embedder.embed("hello")   # hit: served from cache

for e in events:
    print(f"hit={e.hit} stale={e.stale} wrote={e.wrote} mode={e.mode!r}")
# hit=False stale=False wrote=True mode='normal'
# hit=True stale=False wrote=False mode='normal'
```

## Sharing config across methods

Define the config function once, reference it from multiple decorators:

```python
from __future__ import annotations

def _llm_config(self) -> dict:
    return {"model": self.model, "temperature": self.temperature}


class LLM:
    cache: CacheService | None

    def __init__(self, model: str, temperature: float):
        self.cache = CacheService(MemoryStore())
        self.model = model
        self.temperature = temperature

    @cached(config=_llm_config)
    async def generate(self, prompt: str) -> dict:
        ...

    @cached(version="structured:v1", config=_llm_config)
    async def generate_structured(self, prompt: str, schema: dict) -> dict:
        ...
```

By default, `@cached(...)` resolves `self.cache`. If you prefer a different
attribute name, pass `cache="_cache"` explicitly and declare that attribute on the class.

## Excluding inputs from the key

Use `exclude=` to drop arguments that shouldn't affect caching:

```python
@cached(
    config=_embedder_config,
    exclude=frozenset({"request_id", "trace_id"}),
)
async def embed(self, text: str, request_id: str | None = None, trace_id: str | None = None):
    ...
```

## Persistent cache

Swap the store — everything else stays the same:

```python
from pathlib import Path
from hypercache import DiskCacheStore

cache = CacheService(DiskCacheStore(Path("./cache")))
```

**The folder holds 1 GiB unless you say otherwise.** Past `max_size_bytes`, each write drops the
oldest entries, and what they held is computed, and paid for, again. A warning is logged once the
folder is 90% full. Set the limit to what your entries need, or to `None` to keep everything:

```python
cache = CacheService.disk(Path("./cache"), max_size_bytes=20 * 1024**3)
cache = CacheService.disk(Path("./cache"), max_size_bytes=None)
```

The folder takes the limit of whoever opened it last, so give every program that shares it the same one.

## Shared cache in Redis

`pip install "hypercache[redis]"`, then point the store at a Redis or Valkey server. Every
process that uses the same `prefix` shares its entries:

```python
from datetime import timedelta
from hypercache import CacheService

cache = CacheService.redis(
    "rediss://cache.internal:6380/0",
    prefix="my-app:prod:",
    default_ttl=timedelta(days=7),
    hmac_key=signing_key,
    ssl_ca_certs="/etc/ssl/internal-ca.pem",
)
```

- **Connection**: opened on the first read or write, with one second to connect and one to answer
  (`socket_connect_timeout=`, `socket_timeout=`). Other keywords go to `redis.Redis.from_url`. Pass
  `client=` instead of a URL to share one client, and its connection pool, between stores; `close()`
  leaves a client you passed in open.
- **When the server is down or hangs**, a command that times out or loses its connection starts a cooldown of
  `outage_cooldown_seconds=` (15 by default), shared by every store over that client. Until it ends, reads and
  writes give up at once and calls compute without the cache. Then one caller asks the server again, and the
  others go on without it until it answers. Calls already waiting when the server hangs each wait out their own
  `socket_timeout`, side by side. `clear()`, `items()` and `delete_matching()` raise `CacheUnavailable`
  (`hypercache.redis_store`) during a cooldown, so a clear that did not happen is never taken for one that did.
- **Async methods never wait for Redis on the event loop**: `arun`, and so an `async` method with `@cached`, asks it
  from threads of hypercache's own. A store you write yourself gets the same with `waits_on_io = True` on
  its class, and `DiskCacheStore` has it too. The synchronous methods (`run`, `get`, `put`, `clear`) do wait where they are called.
- **Entries are JSON, never pickle.** A value that JSON would change, such as a tuple or an int key, is
  returned to the caller and not stored. Use `@cached(structured=True)`, or pass `serializer=` and
  `deserializer=`.
- **`hmac_key=`** signs each entry together with its key, so an entry somebody edited or copied to
  another key is evicted and recomputed. Set it when anyone else can write to the server: a structured
  entry names the class to rebuild. Only an enum, a dataclass, a named tuple or a Pydantic model is ever rebuilt, and an entry
  that names anything else is evicted, but unsigned it can still choose which of those.
- **`clear()`** and **`items()`** walk the prefix with `SCAN`, never `KEYS` or `FLUSHDB`. `clear()` refuses a
  store with no prefix.
- **`default_ttl=`** applies to entries whose policy has no `ttl`. Without either, an entry stays until
  the server evicts it, so give the server a `maxmemory` and an eviction policy.

## Structured return values

For Pydantic-style models and dataclasses (`pip install "hypercache[pydantic]"` — Pydantic
is the optional extra this snippet needs), use `structured=True` so disk persistence
stores self-describing plain data instead of relying on live Python objects. The same
mode handles nested root containers such as `list[Invoice]`.
`deserialize_structured_value` rebuilds the same model type back, even from a fresh
`CacheService` that never saw the original class instance construct it — the shape a
restarted process actually sees:

```python
from __future__ import annotations

import tempfile
from pathlib import Path

from pydantic import BaseModel
from hypercache import (
    CacheService,
    DiskCacheStore,
    cached,
)


class Invoice(BaseModel):
    number: str
    total: float


class Parser:
    cache: CacheService | None

    def __init__(self, cache: CacheService):
        self.cache = cache

    @cached(
        version="parse:v1",
        structured=True,
    )
    def parse(self, document_id: str) -> Invoice:
        return Invoice(number=document_id, total=42.5)


cache_dir = Path(tempfile.mkdtemp())  # throwaway dir: the demo is self-contained on every run

# Process 1: compute and cache to disk.
cache = CacheService(DiskCacheStore(cache_dir))
result = Parser(cache).parse("INV-001")

# Process 2 (a fresh CacheService over the same directory — no live Python
# objects carried over, the same shape a process restart produces):
cache_restarted = CacheService(DiskCacheStore(cache_dir))
result_restarted = Parser(cache_restarted).parse("INV-001")

assert isinstance(result_restarted, Invoice)
assert result_restarted == result
```

## Direct usage (no decorator)

```python
result = cache.run(
    instance=embedder,
    operation="embed",
    version="embed:v1",
    inputs={"text": "hello"},
    config={"model": embedder.model},
    policy=CachePolicy(),
    compute=lambda: embedder.embed_uncached("hello"),
)
```

## Invalidation

```python
embedder = Embedder()

Embedder.embed.key_for(embedder, "hello")     # inspect key
Embedder.embed.invalidate(embedder, "hello")   # delete one entry
Embedder.embed.clear(embedder)                 # delete all entries for this method
```

## Production notes

- **Thread safety**: `MemoryStore` serializes access on a lock (background refreshes write from daemon threads); `DiskCacheStore` is safe across threads and processes, and `RedisCacheStore` across machines.
- **Cache failures never lose a successful result**: serialization and store-write failures are logged; the caller still gets the computed value. Store-read failures are treated as misses.
- **Evicting is best effort**: `delete()` and a cached method's `invalidate()` log a store's failure and never raise it, so cleaning up after an error cannot hide that error. The entry then stays in the store. On a running event loop with a disk or Redis store they return at once and the eviction follows on another thread; a later read or write of that key through the same `CacheService` comes after it.
- **Bad entries recover**: a failed background refresh logs and keeps serving the stale value; an entry that fails to deserialize is evicted and recomputed. An entry the disk or Redis store cannot read at all, such as a pickle of a class since renamed, is logged and evicted wherever it is met, so `delete_expired()`, `delete_matching()` and `Method.clear()` go on past it.
- **In-process single-flight**: concurrent sync threads or async tasks missing the same key share one computation. A forced refresh waits behind normal work and then recomputes once, so it is never mistaken for a normal result. When the caller that computes is cancelled, one of those waiting computes instead; an error of the computation itself reaches them all. `BYPASS` calls remain independent. Coordination is per `CacheService`, not distributed across processes.
- **Safe shutdown**: call `close()` only after foreground calls and background refreshes finish. It raises `RuntimeError` rather than closing a store out from under active work.
- **The event loop never waits for the disk**: `arun`, and so an `async` method with `@cached`, reads and writes a `DiskCacheStore` from threads of hypercache's own, so another program holding the folder's database costs that call and no other.
- **Typed keys**: equal-looking values of different types (`Path("x")` and `"x"`, tuple and list, UUID and string) key separately. Version 0.3 uses a new injective key schema, so 0.2.x entries cold-miss once after upgrade.

## Design principles

- **No magic**: no hidden method lookups, no Protocols that silently match by name
- **Explicit**: `config=` in the decorator, not a convention on the class
- **DRY**: inputs auto-captured from signature, no duplicate parameter lists
- **IDE-friendly**: named functions, not lambdas; errors surface at import time
