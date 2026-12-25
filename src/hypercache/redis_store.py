from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, TypeVar
from weakref import WeakKeyDictionary

from .types import CacheEntry

log = logging.getLogger(__name__)

ENVELOPE_VERSION = 1
SIGNATURE_MARK = b"hc1:"
SIGNATURE_BYTES = len(SIGNATURE_MARK) + hashlib.sha256().digest_size * 2 + len(b":")
KEYS_PER_COMMAND = 500
T = TypeVar("T")


class CacheUnavailable(ConnectionError):
    """The server gave no answer moments ago, so it was not asked again."""


class _Outage:
    """Whether the server behind one client answers, shared by every store over that client."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._retry_at: float | None = None

    def ask(self, command: Callable[[], T], cooldown: float) -> T:
        """`command`, refused at once while the server is out; then one caller tries it again."""
        self._admit(cooldown)
        try:
            answer = command()
        except Exception as error:
            self._note_failure(error, cooldown)
            raise
        with self._lock:
            self._retry_at = None
        return answer

    def _admit(self, cooldown: float) -> None:
        with self._lock:
            if self._retry_at is None:
                return
            now = time.monotonic()
            if now < self._retry_at:
                raise CacheUnavailable(
                    f"Redis gave no answer; it is asked again in {self._retry_at - now:.1f} s"
                )
            self._retry_at = now + cooldown

    def _note_failure(self, error: Exception, cooldown: float) -> None:
        """Any other error says nothing about the server, so the next caller may ask it."""
        is_out = _names_no_answer(error)
        with self._lock:
            starts = is_out and self._retry_at is None
            if is_out:
                self._retry_at = time.monotonic() + cooldown
            elif self._retry_at is not None:
                self._retry_at = time.monotonic()
        if starts:
            log.warning(
                "Redis gave no answer (%s: %s); its cache is skipped, "
                "and it is asked again every %s s",
                type(error).__name__,
                error,
                cooldown,
            )


_outages: WeakKeyDictionary[Any, _Outage] = WeakKeyDictionary()
_outages_lock = threading.Lock()


def _share_outage(client: Any) -> _Outage:
    with _outages_lock:
        return _outages.setdefault(client, _Outage())


class RedisCacheStore:
    """Redis- or Valkey-backed store, shared by every process that uses its prefix.

    The connection opens on the first read or write, never at construction, as in `DiskCacheStore`.
    """

    waits_on_network = True

    def __init__(
        self,
        url: str | None = None,
        *,
        client: Any | None = None,
        prefix: str = "hypercache:",
        default_ttl: timedelta | float | None = None,
        hmac_key: bytes | str | None = None,
        serializer: Callable[[Any], Any] | None = None,
        deserializer: Callable[[Any], Any] | None = None,
        socket_connect_timeout: float = 1.0,
        socket_timeout: float = 1.0,
        outage_cooldown_seconds: float = 15.0,
        scan_count: int = 500,
        **redis_kwargs: Any,
    ) -> None:
        if (url is None) == (client is None):
            raise ValueError("Pass exactly one of url or client")
        if client is not None and redis_kwargs:
            raise ValueError(f"client= is already connected; it cannot take {sorted(redis_kwargs)}")
        if hmac_key is not None and not hmac_key:
            raise ValueError("hmac_key is empty; pass None to store entries unsigned")
        self._url = url
        self._client = client
        self._owns_client = client is None
        self._outage = _Outage() if client is None else _share_outage(client)
        self._outage_cooldown_seconds = outage_cooldown_seconds
        self._prefix = prefix if not prefix or prefix.endswith(":") else f"{prefix}:"
        self._default_ttl = default_ttl
        self._hmac_key = hmac_key.encode("utf-8") if isinstance(hmac_key, str) else hmac_key
        self._serializer = serializer
        self._deserializer = deserializer
        self._scan_count = scan_count
        self._connection_options = {
            "socket_connect_timeout": socket_connect_timeout,
            "socket_timeout": socket_timeout,
            **redis_kwargs,
        }
        self._open_lock = threading.Lock()

    def get(self, key: str) -> CacheEntry | None:
        full_key = self._prefix + key
        raw = self._ask(lambda client: client.get(full_key))
        if raw is None:
            return None
        entry = self._read_entry(full_key, raw)
        if entry is None:
            self._ask(lambda client: client.unlink(full_key))
        return entry

    def set(self, key: str, entry: CacheEntry, ttl: timedelta | float | None = None) -> None:
        full_key = self._prefix + key
        seconds = _count_seconds(self._default_ttl if ttl is None else ttl)
        if seconds is not None and seconds <= 0:
            self._ask(lambda client: client.unlink(full_key))
            return
        expiry = {} if seconds is None else {"px": max(1, int(round(seconds * 1000)))}
        self._ask(lambda client: client.set(full_key, self._write_entry(full_key, entry), **expiry))

    def delete(self, key: str) -> None:
        self._ask(lambda client: client.unlink(self._prefix + key))

    def clear(self) -> None:
        """Delete the keys under this store's prefix, and nothing else in the database."""
        if not self._prefix:
            raise ValueError("clear() needs a prefix, or it would empty the whole database")
        for keys in self._scan_keys():
            self._ask(lambda client: client.unlink(*keys))

    def items(self) -> Iterator[tuple[str, CacheEntry]]:
        """Yield the entries under this store's prefix and evict the unreadable ones.

        Without a prefix an unreadable key may belong to someone else, so it is skipped and kept.
        """
        for keys in self._scan_keys():
            unreadable = []
            for scanned, raw in zip(keys, self._ask(lambda client: client.mget(keys))):
                if raw is None:
                    continue
                full_key = _to_bytes(scanned).decode("utf-8", "replace")
                entry = self._read_entry(full_key, raw)
                if entry is None:
                    unreadable.append(scanned)
                else:
                    yield full_key[len(self._prefix) :], entry
            if unreadable and self._prefix:
                self._ask(lambda client: client.unlink(*unreadable))

    def close(self) -> None:
        """Close the connections this store opened; a client passed in stays open."""
        with self._open_lock:
            if self._client is None or not self._owns_client:
                return
            self._client.close()
            self._client.connection_pool.disconnect()

    def _open(self) -> Any:
        client = self._client
        if client is not None:
            return client
        with self._open_lock:
            if self._client is None:
                try:
                    import redis
                except ImportError as exc:
                    raise ImportError(
                        "RedisCacheStore(url) requires redis-py. Install it with "
                        '`pip install "hypercache[redis]"`, or pass a ready `client=`.'
                    ) from exc
                self._client = redis.Redis.from_url(self._url, **self._connection_options)
            return self._client

    def _ask(self, command: Callable[[Any], T]) -> T:
        client = self._open()
        return self._outage.ask(lambda: command(client), self._outage_cooldown_seconds)

    def _scan_keys(self) -> Iterator[list[Any]]:
        pattern = re.sub(r"([*?\[\]\\])", r"\\\1", self._prefix) + "*"
        keys = iter(self._open().scan_iter(match=pattern, count=self._scan_count))
        while batch := self._ask(lambda _: list(islice(keys, KEYS_PER_COMMAND))):
            yield batch

    def _write_entry(self, full_key: str, entry: CacheEntry) -> bytes:
        envelope = {
            "v": ENVELOPE_VERSION,
            "created_at": entry.created_at.isoformat(),
            "expires_at": None if entry.expires_at is None else entry.expires_at.isoformat(),
            "payload": dict(entry.payload),
            "value": self._serializer(entry.value) if self._serializer else entry.value,
        }
        text = json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        raw_json = text.encode("utf-8", "surrogatepass")
        if json.loads(raw_json) != envelope:
            raise TypeError(
                "JSON would change this cache entry (a tuple becomes a list, an int key a string). "
                "Use @cached(structured=True), or pass serializer= and deserializer=."
            )
        return self._signature(full_key, raw_json) + raw_json

    def _read_entry(self, full_key: str, raw: bytes | str) -> CacheEntry | None:
        try:
            envelope = json.loads(self._verify_signature(full_key, _to_bytes(raw)))
            if envelope["v"] != ENVELOPE_VERSION:
                raise ValueError(f"unknown envelope version {envelope['v']!r}")
            if not isinstance(envelope["payload"], Mapping):
                raise ValueError("the envelope's payload is not an object")
            value = envelope["value"]
            expires_at = envelope["expires_at"]
            return CacheEntry(
                value=self._deserializer(value) if self._deserializer else value,
                created_at=_parse_time(envelope["created_at"]),
                expires_at=None if expires_at is None else _parse_time(expires_at),
                payload=envelope["payload"],
            )
        except Exception as exc:
            log.warning(
                "Unreadable cache entry %r: %s: %s",
                full_key,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return None

    def _signature(self, full_key: str, raw_json: bytes) -> bytes:
        if self._hmac_key is None:
            return b""
        signed = full_key.encode("utf-8") + b"\x00" + raw_json
        digest = hmac.new(self._hmac_key, signed, hashlib.sha256).hexdigest()
        return SIGNATURE_MARK + digest.encode("ascii") + b":"

    def _verify_signature(self, full_key: str, raw: bytes) -> bytes:
        if self._hmac_key is None:
            return raw
        signature, raw_json = raw[:SIGNATURE_BYTES], raw[SIGNATURE_BYTES:]
        if not hmac.compare_digest(signature, self._signature(full_key, raw_json)):
            raise ValueError("the signature does not match this key and content")
        return raw_json


def _names_no_answer(error: Exception) -> bool:
    """By name: redis-py and valkey-py each define their own two, and neither is imported here."""
    return any(kind.__name__ in ("ConnectionError", "TimeoutError") for kind in type(error).__mro__)


def _count_seconds(ttl: timedelta | float | None) -> float | None:
    return ttl.total_seconds() if isinstance(ttl, timedelta) else ttl


def _parse_time(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} names no timezone")
    return moment


def _to_bytes(raw: bytes | str) -> bytes:
    return raw.encode("utf-8", "surrogatepass") if isinstance(raw, str) else raw
