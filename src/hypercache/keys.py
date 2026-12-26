from __future__ import annotations

import hashlib
import json
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Mapping
from uuid import UUID

from .types import CacheKey


def make_key(payload: Mapping[str, Any]) -> str:
    return _digest(normalize(dict(payload)))


def build_key(
    *,
    instance: Any,
    operation: str,
    version: str,
    inputs: Mapping[str, Any],
    config: dict[str, Any] | None = None,
) -> CacheKey:
    payload = {
        "version": version,
        "instance": instance_name(instance),
        "operation": operation,
        "config": normalize(config) if config else {},
        "inputs": normalize(dict(inputs)),
    }
    return CacheKey(key=make_key(payload), payload=payload)


def instance_name(instance: Any) -> str:
    # A str is a literal name, mirroring delete_matching(instance="...") —
    # otherwise every string caller would collide under "builtins.str".
    if isinstance(instance, str):
        return instance
    cls = instance.__class__
    return f"{cls.__module__}.{cls.__qualname__}"


def normalize(value: Any) -> Any:
    """`value` as JSON-safe data that differs wherever two values differ in class or content."""
    return _normalize(value, (), is_dumped=False)


def _normalize(value: Any, holders: tuple[int, ...], *, is_dumped: bool) -> Any:
    """`holders` are the models around `value`; `is_dumped` says its model's dump tells it too."""
    if isinstance(value, type):
        type_name = f"{value.__module__}.{value.__qualname__}"
        if hasattr(value, "model_json_schema") and callable(value.model_json_schema):
            return _tagged(
                "pydantic_type",
                type=type_name,
                schema=normalize(value.model_json_schema()),
            )
        return _tagged("type", value=type_name)
    if is_dataclass(value):
        return _tagged(
            "dataclass",
            type=f"{type(value).__module__}.{type(value).__qualname__}",
            value={
                field.name: _normalize(getattr(value, field.name), holders, is_dumped=False)
                for field in fields(value)
            },
        )
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return _normalize_model(value, holders)
    if isinstance(value, Path):
        return _tagged("path", value=str(value))
    if isinstance(value, datetime):
        return _tagged("datetime", value=value.isoformat())
    if isinstance(value, date):
        return _tagged("date", value=value.isoformat())
    if isinstance(value, time):
        return _tagged("time", value=value.isoformat())
    if isinstance(value, Decimal):
        return _tagged("decimal", value=str(value))
    if isinstance(value, UUID):
        return _tagged("uuid", value=str(value))
    if isinstance(value, bytes):
        return _tagged(
            "bytes",
            sha256=hashlib.sha256(value).hexdigest(),
            size=len(value),
        )
    if isinstance(value, Enum):
        cls = type(value)
        return _tagged(
            "enum",
            type=f"{cls.__module__}.{cls.__qualname__}",
            value=normalize(value.value),
        )
    if isinstance(value, (set, frozenset)):
        items = [_normalize(item, holders, is_dumped=is_dumped) for item in value]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
        return _tagged("frozenset" if isinstance(value, frozenset) else "set", value=items)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, tuple):
        items = [_normalize(item, holders, is_dumped=is_dumped) for item in value]
        if hasattr(value, "_fields"):
            cls = type(value)
            return _tagged("namedtuple", type=f"{cls.__module__}.{cls.__qualname__}", value=items)
        return _tagged("tuple", value=items)
    if isinstance(value, list):
        return [_normalize(item, holders, is_dumped=is_dumped) for item in value]
    if isinstance(value, Mapping):
        pairs = [
            [_normalize(each, holders, is_dumped=is_dumped) for each in pair]
            for pair in value.items()
        ]
        return _tag_mapping(pairs)
    if is_dumped:
        return _tagged("as_dumped", type=f"{type(value).__module__}.{type(value).__qualname__}")
    raise TypeError(
        f"Unsupported cache value {type(value)!r}. Shape it explicitly with "
        "@cached(inputs=...), @cached(config=...), or JSON-safe call arguments."
    )


def _normalize_model(value: Any, holders: tuple[int, ...]) -> dict[str, Any]:
    """A model keyed by every field it holds, whatever its own dump leaves out.

    The dump alone is the key where it tells the same, as it was before fields were compared."""
    if id(value) in holders:
        return _tagged("holder", steps_out=holders[::-1].index(id(value)))
    model_type = type(value)
    type_name = f"{model_type.__module__}.{model_type.__qualname__}"
    dump = value.model_dump(mode="python")
    written = normalize(dump)
    names = getattr(model_type, "model_fields", None)
    if names is None:
        return _tagged("pydantic", type=type_name, value=written)

    held = [(name, vars(value)[name]) for name in names if name in vars(value)]
    held += (getattr(value, "model_extra", None) or {}).items()
    inside = (*holders, id(value))
    fields_held = _tag_mapping(
        [
            [name, _normalize(item, inside, is_dumped=_is_in_dump(name, names.get(name), dump))]
            for name, item in held
        ]
    )
    if _digest(fields_held) == _digest(written):
        return _tagged("pydantic", type=type_name, value=written)
    return _tagged("pydantic", type=type_name, fields=fields_held, dump=_digest(written))


def _is_in_dump(name: str, field: Any, dump: Any) -> bool:
    written_as = (name, getattr(field, "alias", None), getattr(field, "serialization_alias", None))
    return isinstance(dump, Mapping) and any(each in dump for each in written_as if each)


def _tag_mapping(pairs: list[list[Any]]) -> dict[str, Any]:
    pairs.sort(key=lambda pair: json.dumps(pair[0], sort_keys=True, ensure_ascii=False))
    # Tag every mapping. Otherwise a user dict could imitate one of the
    # internal tagged shapes and collide with a value of another type.
    return _tagged("mapping", value=pairs)


def _digest(normalized: Any) -> str:
    serialized = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _tagged(kind: str, **data: Any) -> dict[str, Any]:
    return {"__hypercache_type__": kind, **data}
