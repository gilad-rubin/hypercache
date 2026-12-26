# API Reference

## Decorator

### `@cached(...)`

All arguments are keyword-only (note the leading `*`):

```text
@cached(
    *,
    version: str = "v1",                # key namespace; bump to invalidate
    policy: CachePolicy = CachePolicy(),  # TTL, stale window, None handling
    operation: str | None = None,       # defaults to function name
    cache: str | Callable = "cache",    # attribute holding the CacheService (declared on the class), or a function from self to it
    cache_attr: str | None = None,      # legacy alias for cache; pass at most one
    config: Callable | None = None,     # instance state for key (takes self, returns dict)
    inputs: Callable | None = None,     # override input capture (takes self + args)
    exclude: frozenset[str] | None = None,  # arg names to exclude from key
    serialize: Callable | None = None,  # custom serialization for cached value
    deserialize: Callable | None = None,  # custom deserialization
    structured: bool = False,          # built-in JSON-safe dataclass/Pydantic codec
)
```

Because the signature is keyword-only, `@cached("v1", CachePolicy())` raises `TypeError` — pass `version=` and `policy=` by name.

Validation happens at decoration (import) time, not first call:

- The owning class must declare the cache attribute (`cache: CacheService | None`), or defining the class raises `TypeError` (on Python 3.9 to 3.11, a `RuntimeError` caused by it). A function passed as `cache=` is not checked.
- Every name in `exclude=` must exist in the method's signature (checked only when `inputs=` is not supplied).
- `@cached` supports instance methods only. Plain functions and `@staticmethod`/`@classmethod` descriptors visible to `@cached` are rejected at decoration time. If an outer decorator hides that shape until binding (for example, `@staticmethod` placed above `@cached`), the first call raises a clear `TypeError`.
- `structured=True` is mutually exclusive with `serialize=` and `deserialize=`.

### Upgrading from 0.2.x

**The default cache attribute changed from `_cache` to `cache` in 0.3.0**, and the class must now
declare it. A class that still uses `_cache` with a bare `@cached(...)` fails while it is being
defined:

```text
TypeError: Embedder.embed uses @cached(cache='cache') but Embedder does not declare `cache: CacheService | None`.
```

On Python 3.9 to 3.11 this `TypeError` arrives as the cause of a `RuntimeError`. To keep the old
name, declare it and pass it to the decorator:

```python
class Embedder:
    _cache: CacheService | None

    @cached(cache="_cache")
    def embed(self, text: str) -> dict: ...
```

Or rename `self._cache` to `self.cache` and declare `cache: CacheService | None`.

A `@cached` method also returns the value itself now. In 0.2.x it returned a `CacheResult`, so
remove `.value` from those calls.

### Calling a cached method

If the cache attribute resolves to `None`, the method runs uncached. Hypercache never
removes control-looking keyword arguments from a method call; names such as
`_cache_mode` remain ordinary application parameters.

The decorated method becomes a `CachedMethod` descriptor with helper methods:

- `Class.method.key_for(instance, *args, **kwargs)` — compute cache key without calling
- `Class.method.cache_request_for(instance, *args, **kwargs)` — full `CacheKey` (key + payload)
- `Class.method.invalidate(instance, *args, **kwargs)` — delete specific cached entry
- `Class.method.clear(instance)` — delete all cached entries for this method

(`invalidate_cache` and `clear_cache` are legacy aliases for the last two.)

If the value the method returns fails to serialize, the computed value is still returned to the caller; the entry is not written and the error is logged (`hypercache.service` logger).

## CacheService

```python
cache = CacheService(store)          # from any CacheStore
cache = CacheService.memory()        # convenience: in-memory
cache = CacheService.disk(path)      # convenience: disk-backed, 1 GiB (max_size_bytes=)
cache = CacheService.redis(url)       # convenience: Redis or Valkey, shared by many processes
```

### Methods

| Method | Description |
|--------|-------------|
| `get(key)` | Get cached value or None |
| `get_entry(key)` | Get the full `CacheEntry` (value + timestamps + payload) or None |
| `put(key, value, payload=, ttl=, ttl_seconds=)` | Store a value (pass `ttl` or `ttl_seconds`, not both) |
| `delete(key)` | Delete a single entry |
| `clear()` | Delete all entries |
| `delete_expired()` | Clean up expired entries |
| `delete_matching(instance=, operation=, version=, predicate=)` | Delete by filter; `predicate` is `(key, entry) -> bool` |
| `run(...)` | Sync compute-or-cache, returns `CacheResult` |
| `arun(...)` | Async compute-or-cache, returns `CacheResult` |
| `make_key(payload)` | Static: deterministic key for a payload dict |
| `close()` | Close the underlying store; raises `RuntimeError` while computations or background refreshes are active |

`run`/`arun` accept `instance=` as an object (keyed by `module.qualname` of its class) or as a plain string used literally as the instance name — the same value `delete_matching(instance=...)` matches against.

## CacheResult

`run`/`arun` return a `CacheResult`:

| Field | Meaning |
|-------|---------|
| `value` | The computed or cached value |
| `source` | `"cache"`, `"compute"`, or `"shared"` (joined a single-flight computation) |
| `cached` | Convenience: `source == "cache"` |
| `key` | The cache key string |
| `payload` | The key payload (version, instance, operation, config, inputs) |
| `is_stale` / `stale` | Value was past its stale window when served |
| `is_refreshing` / `refreshing` | This call started a background refresh |

## CacheKey and CacheEntry

`CacheKey(key, payload)` pairs the SHA-256 key string with the normalized payload used
to build it. `CachedMethod.cache_request_for(...)` returns this type.

`CacheEntry(value, created_at, expires_at=None, payload={})` is the value stored by a
backend. `is_expired()` and `is_stale(stale_after)` evaluate its timestamps against an
optional explicit `now=` value. Its compatibility `metadata` property returns
`{"payload": dict(entry.payload)}`.

## CachePolicy

```text
CachePolicy(
    ttl: timedelta | float | None = None,    # time to live; a number is seconds
    stale: timedelta | float | None = None,  # stale window (must be < ttl)
    cache_none: bool = False,           # whether to cache None results
    refresh_in_background: bool = False,  # refresh stale values in background
)
```

Background refresh runs sync methods in a daemon thread and async methods as an
event-loop task (the service holds a strong reference until it finishes). A
refresh failure is logged and the stale value keeps being served.

Normal and forced-refresh misses are single-flighted per `CacheService` and cache key.
Concurrent sync threads and async tasks share one computation. A `REFRESH` arriving
behind a normal flight waits for it and then recomputes once; other refresh callers join
that recomputation. A normal caller arriving behind a refresh joins the fresher work.
`BYPASS` deliberately does not join a flight. This coordination is in-process; separate
services or processes can still compute the same key concurrently. A computation that
recursively requests its own key raises `RuntimeError` instead of deadlocking; the key
remains retryable.

## CacheMode

| Mode | Behavior |
|------|----------|
| `NORMAL` | Read cache, compute on miss, write |
| `BYPASS` | No read, no write — compute only |
| `REFRESH` | No read; recompute and overwrite |

Apply a mode to an explicit call scope with `use_cache_mode`:

```python
from hypercache import CacheMode, use_cache_mode

with use_cache_mode(CacheMode.BYPASS):
    value = service.expensive_call("input")
```

The override is task- and thread-local and resets when the block exits. Calls outside
the block use `NORMAL`. This avoids reserving magic keyword names in decorated method
signatures.

## Key normalization

Inputs and `config=` values are normalized to JSON-safe shapes before hashing. Supported types:

- `str`, `int`, `float`, `bool`, `None`
- `dict` and other mappings (all mappings use a tagged pair encoding, so `{1: x}` and `{"1": x}` key differently), `list`, `tuple`, `set`, `frozenset`
- dataclasses, named tuples and Pydantic models, including their concrete type identity
- `datetime` / `date` / `time`, `Decimal`, `UUID`, and `Path`
- `Enum` members, including their concrete enum type
- `bytes` (keyed by SHA-256 digest and size, not content)
- classes (as `module.QualName`; Pydantic model classes also include their JSON schema)

A Pydantic model is keyed by every field it holds, in the class it holds it in, whatever its own dump
leaves out: a field only a subclass has, a field with `exclude=True`, a value its serializer masks. To
keep one of these out of the key, such as a trace id, shape the call with `inputs=`. Private
attributes are not part of the key. A value of an unsupported type, such as
`SecretStr`, is keyed only by what its field's serializer writes, so two that it masks alike share a
key; where the dump leaves such a value out, the call raises `TypeError`.

Mappings and non-JSON-native types use tagged shapes, so equal-looking values of different types key
differently and user mappings cannot imitate internal type tags. Anything else raises `TypeError` at call time — shape it explicitly with
`inputs=` or `config=`, or exclude it from the key. Version 0.3 therefore cold-misses
0.2.x keys once after upgrade. Hypercache never calls a magic
`cache_key()` method.

## Structured return values

For methods returning dataclasses, Pydantic models, or containers holding them, enable
the built-in codec explicitly:

```python
@cached(
    version="parse:v1",
    structured=True,
)
def parse(self, document_id: str) -> list[Invoice]: ...
```

The public `serialize_structured_value` / `deserialize_structured_value` functions remain
available for direct `CacheService.run` use and custom integrations. The codec stores a
self-describing JSON-safe envelope (`{"__hypercache__": "structured:v1", "kind": "dataclass", "type": "module:QualName", "data": {...}}`), so a fresh process rebuilds the original type without registering anything. Nested and root containers, models, named tuples, `Optional`/`Union` fields, enums, tuples, sets, frozensets, `bytes`, `Path`, `datetime`/`date`/`time`, `Decimal`, and `UUID` fields round-trip.

A Pydantic model comes back with the value of every field, whatever its aliases, and with the same
fields unset, so `model_dump(exclude_unset=True)` says the same before and after, at any depth. Its
fields are read by alias or name. The envelope gains `by_name` only for a model that this would
mix up (true: by the fields' own names alone; false: in the model's default way), and `unset` only
when a field was left unset. Constraints:

- A model is dumped and read back as it is saved, to find the form that gives it back. A field its
  own dump leaves out (`exclude=True`) is never written and comes back as its default, a field its
  serializer rewrites comes back as written, and private attributes come back as their defaults.
- Every model, dataclass and named tuple comes back in its own class, also where a field declares its
  base class, a union or `Any`. A value that no form gives back raises `TypeError` as it is saved:
  the caller gets it, it is not cached, and the error is logged.
- A subclass of a built-in container or scalar, such as `defaultdict`, comes back as the built-in.
- An entry from an earlier version does not say how to read it. Where one field's alias is another
  field's name, a field can come back with the other's value: raise that method's `version`.
- Before Pydantic 2.11, a field with an alias comes back only in a model, and only when it is
  written and read by the same alias (`alias=`, `alias_generator=`).
- The type must be importable (`module:QualName`) — locally defined classes raise at serialize time.
- Every leaf must be JSON-safe or one of the explicitly supported types above; unsupported values and non-finite floats raise `TypeError` instead of leaking backend-specific objects into the envelope.
- Deserialization imports the recorded module, so only load cache data you trust (the default `DiskCacheStore` already pickles, which carries the same trust requirement).

## Compatibility aliases

The following pre-0.3 names remain supported for compatibility but are not needed in
new code:

- `cache_attr=` is an alias for `cache=` on `@cached`.
- `CachedMethod.invalidate_cache(...)` and `.clear_cache(...)` alias `.invalidate(...)` and `.clear(...)`.
- `CacheService.delete_matching(method_name=...)` aliases `operation=`.
- `hypercache._observer` re-exports the public observer API.
- `CacheEntry.metadata` remains a read-only compatibility view of its payload.

## Stores

All stores implement the `CacheStore` protocol (`get`, `set`, `delete`, `clear`, `items`, `close`):

- `MemoryStore(max_entries=1024)` — in-memory LRU, thread-safe. Ignores TTL on write; expired entries are dropped on read or via `delete_expired()`, and `max_entries` bounds memory either way.
- `DiskCacheStore(cache_dir, max_size_bytes=1024**3)` — disk-backed via `diskcache`, safe across threads and processes. Past `max_size_bytes` each write drops the oldest entries, with one warning at 90% of it; `None` sets no limit. The limit is kept in the folder, and the last program to open it sets it. An entry that cannot be read is logged, evicted and treated as missing. The directory and its database are created on the first read or write, so constructing a store (as rendering a configuration form does for every component it describes) leaves no cache files behind.
- `RedisCacheStore(url, ...)`: entries in Redis or Valkey, shared by every process that uses the same prefix. See [Redis and Valkey](#redis-and-valkey).

A store whose calls wait on a disk or a network says so with `waits_on_io = True` on its class, and
`arun` then calls it from hypercache's own threads, never on the event loop. `DiskCacheStore` and
`RedisCacheStore` do. The flag's first name, `waits_on_network`, still works.

## Redis and Valkey

Install the extra with `pip install "hypercache[redis]"`. `CacheService.redis(url, **options)` returns
a `CacheService` over `RedisCacheStore(url, **options)`:

```python
from datetime import timedelta
from hypercache import CacheService

cache = CacheService.redis(
    "redis://localhost:6379/0",
    prefix="my-app:prod:",
    default_ttl=timedelta(days=7),
)
```

Every option except `url` is keyword-only:

| Option | Default | Meaning |
|--------|---------|---------|
| `url` | `None` | Server address, for `redis.Redis.from_url`. Pass exactly one of `url` and `client`, or construction raises `ValueError` |
| `client` | `None` | A synchronous client you already have. `close()` leaves it open, and its own timeouts apply |
| `prefix` | `"hypercache:"` | Start of every key. A missing final `:` is added |
| `default_ttl` | `None` | Lifetime, as a `timedelta` or seconds, of entries whose policy has no `ttl`. With neither, an entry has no expiry |
| `hmac_key` | `None` | `bytes` or `str` that signs each entry together with its key. An empty key raises `ValueError` |
| `serializer`, `deserializer` | `None` | Functions that turn a value into JSON-safe data and back, for the whole store |
| `socket_connect_timeout` | `1.0` | Seconds to wait for a connection. Used with `url` only |
| `socket_timeout` | `1.0` | Seconds to wait for an answer. Used with `url` only |
| `outage_cooldown_seconds` | `15.0` | Seconds to leave the server alone after it gives no answer |
| `scan_count` | `500` | `COUNT` hint for the `SCAN` behind `clear()` and `items()` |
| any other keyword | | Passed to `redis.Redis.from_url`, such as `ssl_ca_certs=`. With `client`, raises `ValueError` |

**Connection.** Construction does not import `redis` or connect; the first read or write does both. If
the `redis` package is missing, cached calls log the `ImportError` and compute without the cache.

**What can be stored.** Entries are JSON, never pickle. A value that JSON would change, such as a tuple
or a dict with int keys, is returned to the caller and not stored, and the error is logged. Use
`@cached(structured=True)`, or pass `serializer=` and `deserializer=`.

**Signing.** With `hmac_key=`, an entry that was edited, copied to another key, or written without that
key is evicted and recomputed. Give every process that shares a prefix the same key, or each evicts what
the others wrote.

**Outages.** A connection error or a timeout starts the cooldown, which all stores over one `client`
share. Until it ends, no command is sent:

| Call | During the cooldown |
|------|---------------------|
| `run`, `arun`, cached methods | Compute without the cache |
| `get(key)` | Returns `None` |
| `delete(key)`, `Method.invalidate(...)` | Log a warning; the entry stays in the server |
| `get_entry`, `put`, `clear`, `delete_expired`, `delete_matching`, `Method.clear(...)` | Raise `CacheUnavailable` |

`CacheUnavailable` is a `ConnectionError`; import it from `hypercache.redis_store`. After the cooldown one
caller tries the server, and the others go on without it until it answers.

**Clearing.** `clear()` deletes only the keys under `prefix`, found with `SCAN`. With an empty prefix it
raises `ValueError`.

## Telemetry

`observe_cache(fn)` installs a scoped observer (thread- and task-local via `ContextVar`); each completed cached call emits one `CacheTelemetry(hit, stale, refreshing, wrote, mode, instance, operation, shared=False)`. `shared=True` identifies callers that joined a single-flight computation. `CacheObserver` is the callback type alias. Observer exceptions are logged and swallowed.
