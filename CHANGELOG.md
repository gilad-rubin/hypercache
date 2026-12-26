# Changelog

## [0.3.0] - 2026-12-26

### Breaking changes

- **`@cached` looks for the service in `self.cache`; in 0.2.x it was `self._cache`.** The class must also declare that attribute now. A class that still uses `_cache` fails while it is being defined, with a `TypeError` (on Python 3.9 to 3.11, a `RuntimeError` caused by that `TypeError`). To keep the old name, declare it on the class and pass it to each decorator:

  ```python
  class Embedder:
      _cache: CacheService | None

      @cached(cache="_cache")
      def embed(self, text: str) -> dict: ...
  ```

  Or rename `self._cache` to `self.cache` and declare `cache: CacheService | None`. Decorators that already pass `cache_attr="_cache"` need only the declaration.
- **A `@cached` method returns the value itself.** In 0.2.x it returned a `CacheResult` whenever a cache was set, so remove `.value` from those calls. `CacheService.run` and `arun` still return a `CacheResult`.

### Added

- `max_size_bytes=` on `DiskCacheStore` and `CacheService.disk`. The disk cache always dropped its oldest entries past 1 GiB without saying so; that is still the default, now documented, logged as a warning at 90%, and lifted by `None`.
- `RedisCacheStore` and `CacheService.redis(...)`: a cache in Redis or Valkey that many processes share (`pip install "hypercache[redis]"`). Entries are JSON with their timestamps, optionally signed with `hmac_key=`; `redis` is imported and connected on the first read or write. A server that is down or hangs costs the cache and never the answer, and async methods never wait for it on the event loop.

### Fixed

- `CacheMode.BYPASS` no longer writes the computed value to the store (docs always said it didn't).
- `run(instance="name")` now keys the string as a literal instance name instead of `builtins.str`, so distinct names no longer share cache entries and `delete_matching(instance="name")` finds them.
- `MemoryStore` is thread-safe (background refresh threads could previously corrupt it — reproducible `KeyError` under concurrent access).
- Async background refresh tasks are strongly referenced until done; they could previously be garbage-collected mid-flight, leaving the key marked as refreshing forever.
- A `serialize=` failure no longer discards the computed value: the caller gets the result, the write is skipped, and the error is logged.
- Dataclass fields with `init=False` now survive the structured-codec round trip instead of silently resetting.
- The structured envelope is JSON-safe: `datetime`/`date`/`time`, `Decimal`, and `UUID` fields are encoded with markers instead of passing through as Python objects (old entries still deserialize).
- `serialize_structured_value` no longer double-wraps the envelope (old double-wrapped entries still deserialize).
- Cache keys: `normalize()` supports `datetime`/`date`/`time`, `Decimal`, `UUID`, `frozenset`, and `Enum` members; dicts with non-string keys no longer collide with their string-keyed twins (`{1: x}` vs `{"1": x}`).
- `exclude=` names are validated against the method signature at decoration time; `@cached` on `@staticmethod`/`@classmethod` fails at decoration time, and calling a decorated module-level function raises a clear error.
- Cache-store read and write failures now fail open for compute-or-cache calls: successful computations are returned while the backend error is logged.
- Typed key normalization distinguishes equal-looking values of different types, including paths/UUIDs/temporal values versus strings and tuples/sets/frozensets versus lists.
- The undocumented `cache_key()` normalization convention was removed; unsupported values must use explicit `inputs=` / `config=` shaping.
- A forced refresh arriving during a normal same-key computation now waits and then recomputes; previously it joined the normal flight and silently skipped its refresh callback.
- `CacheService.close()` now refuses to close the store while computations or background refreshes are active.
- `DiskCacheStore` creates its directory and database on first use instead of at construction, so building a store — which rendering a configuration form does for every component it describes — no longer scatters empty cache directories. `close()` before first use is a no-op.
- Two arguments no longer share a key, and so an answer, when they differ only in what a Pydantic dump leaves out (a field of a subclass, the class itself, an `exclude=True` field, a string or other supported value its serializer masks) or are two classes of named tuple. A value of an unsupported type, such as `SecretStr`, is still told apart only by what its field's serializer writes.
- A child process forked after an async cached call no longer hangs on its own first one, nor on a computation, refresh or eviction that a thread of its parent was at.
- A structured entry gives back every model, dataclass and named tuple in its own class; a subclass came back as the class its field declares, without its own fields, and a named tuple as a tuple. A value that cannot be given back is returned to the caller and not cached. Entries already kept stay as they are, so raise that method's `version` if it returns such a value.
- One unreadable disk entry no longer stops `delete_expired()`, `delete_matching()` and `Method.clear()`: it is logged and evicted, as in Redis.
- An async cached call no longer holds the event loop, for up to 60 seconds, while another program holds a disk cache's database.
- A Pydantic model or dataclass whose fields have aliases reads back from a structured entry. It was saved by field name and read by alias, so a required field made every call recompute and an optional one came back as its default. Entries already kept read back too, except where one field's alias is another field's name: there a field can come back with the other's value, so raise that method's `version`.
- A Pydantic model reads back with the same fields unset, at any depth; every field came back set, so `model_dump(exclude_unset=True)` changed after a cache hit.
- A cancelled call no longer fails the callers that share its computation: one of those waiting computes instead, and the others wait for it. An error of the computation itself still reaches every caller.
- The structured codec rebuilds only an enum, a dataclass, a named tuple or a Pydantic model. An entry naming anything else, or a module or class that exits as it loads, is evicted and recomputed; it could call what it named, or end the process.

### Changed

- Cache-hit overhead dropped roughly 4x in local benchmarks (~71µs → ~17µs on Python 3.13): the method signature is captured once at decoration time and the bound wrapper is cached per instance. The cache attribute is now resolved per call (was per attribute access), so enabling/disabling `self.cache` after first use takes effect immediately.
- Sync and async same-key misses are single-flighted per `CacheService`; joined callers return `CacheResult.source == "shared"` and telemetry sets `shared=True`. `BYPASS` remains independent.
- Recursive same-key computations fail fast instead of joining their own flight and deadlocking; later calls can retry.
- `structured=True` selects the built-in JSON-safe structured codec without repeating serializer arguments, including for root containers such as `list[Model]`.
- Key normalization now uses an injective tagged schema for mappings and typed values. Existing 0.2.x entries cold-miss once after upgrade.
- Per-call mode overrides now use the explicit, scoped `use_cache_mode(...)` context manager. The undocumented `_cache_mode`, `__cache_control__`, and `hypercache__*` keyword interception was removed, so decorated methods may use those names normally.
- `CacheService.delete()` and a cached method's `invalidate()` log a store's failure instead of raising it, so cleaning up after an error cannot hide that error.
- A release tests, builds, checks and uploads the package before it pushes the version commit and tag, refuses a version whose tag exists, and uploads through PyPI trusted publishing instead of a stored token.
- A Pydantic model argument that holds a nested model, or a value its dump leaves out, has a new key, and so has a named tuple, compared with builds of `main` made before this release.
- An argument whose `exclude=True` field holds an unsupported type now raises `TypeError`, as any other unsupported value does; shape the call with `inputs=`.
- A store's flag for being asked off the event loop is `waits_on_io`; `waits_on_network` still works. On an event loop, `CacheService.delete()` and `invalidate()` now return at once with a disk store too.
- `CachePolicy` `ttl` and `stale` accept a `timedelta` or a number of seconds (stored as a `timedelta`); anything else raises `TypeError` at construction instead of failing at the first call.

## [0.2.2] - 2026-03-29

- Lowered the declared minimum supported Python version from 3.12 to 3.9.
- Expanded package classifiers to list Python 3.9 through 3.13.
- Updated CI to validate the minimum supported version on Python 3.9.

## [0.2.1] - 2026-03-29

- Added a public cache observer API with `observe_cache`, `CacheObserver`, and `CacheTelemetry`.
- Kept `hypercache._observer` as a compatibility shim while moving the implementation to `hypercache.observer`.
- Exported the observer helpers from the package root and documented scoped telemetry usage in the README.
- Added sync, async, and nested-scope tests for cache telemetry observation.

## [0.1.0] - 2026-03-27

- Introduced the compact `hypercache` architecture built around `CacheService`, `CachePolicy`, and `@cached`.
- Added in-memory and disk-backed stores.
- Standardized on the `hypercache` package name.
