from __future__ import annotations

import base64
import math
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from importlib import import_module
from inspect import signature
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints
from uuid import UUID

MARKER = "__hypercache__"
STRUCTURED_V1 = "structured:v1"
DICT_V1 = "dict:v1"
BYTES_V1 = "bytes:v1"
PATH_V1 = "path:v1"
ENUM_V1 = "enum:v1"
TUPLE_V1 = "tuple:v1"
SET_V1 = "set:v1"
FROZENSET_V1 = "frozenset:v1"
DATETIME_V1 = "datetime:v1"
DECIMAL_V1 = "decimal:v1"
UUID_V1 = "uuid:v1"

_TEMPORAL_KINDS = {"datetime": datetime, "date": date, "time": time}
_PLAIN_TYPES = (str, int, float, bytes, type(None))
_BY_NAME = {"by_alias": False, "round_trip": True}
_BY_ALIAS = {"by_alias": True, "round_trip": True}


def serialize_structured_value(value: Any) -> Any:
    """Encode structured values and their containers as JSON-safe data."""
    return _to_plain_data(value)


def deserialize_structured_value(value: Any) -> Any:
    """Rebuild values encoded by :func:`serialize_structured_value`.

    A named module or class that exits as it loads is refused like any other unreadable value."""
    try:
        return _from_plain_data(value)
    except SystemExit as stop:
        raise TypeError("A class this cache entry names exits as it is rebuilt") from stop


def _to_plain_data(value: Any) -> Any:
    kind = _structured_kind(type(value))
    if kind is not None:
        dump_options, reading = _find_reading(value) if _tracks_unset(value) else ({}, {})
        return {
            MARKER: STRUCTURED_V1,
            "kind": kind,
            "type": _type_path(type(value)),
            "data": _plain_fields(value, dump_options),
            **reading,
        }
    if isinstance(value, bytes):
        return {
            MARKER: BYTES_V1,
            "data": base64.b64encode(value).decode("ascii"),
        }
    if isinstance(value, Path):
        return {MARKER: PATH_V1, "data": str(value)}
    if isinstance(value, datetime):
        return {MARKER: DATETIME_V1, "kind": "datetime", "data": value.isoformat()}
    if isinstance(value, date):
        return {MARKER: DATETIME_V1, "kind": "date", "data": value.isoformat()}
    if isinstance(value, time):
        return {MARKER: DATETIME_V1, "kind": "time", "data": value.isoformat()}
    if isinstance(value, Decimal):
        return {MARKER: DECIMAL_V1, "data": str(value)}
    if isinstance(value, UUID):
        return {MARKER: UUID_V1, "data": str(value)}
    if isinstance(value, Enum):
        return {
            MARKER: ENUM_V1,
            "type": _type_path(type(value)),
            "data": _to_plain_data(value.value),
        }
    if isinstance(value, tuple):
        return {MARKER: TUPLE_V1, "data": [_to_plain_data(item) for item in value]}
    if isinstance(value, (set, frozenset)):
        marker = FROZENSET_V1 if isinstance(value, frozenset) else SET_V1
        return {MARKER: marker, "data": [_to_plain_data(item) for item in value]}
    if isinstance(value, list):
        return [_to_plain_data(item) for item in value]
    if isinstance(value, Mapping):
        return {
            MARKER: DICT_V1,
            "data": [
                {"key": _to_plain_data(key), "value": _to_plain_data(item)}
                for key, item in value.items()
            ],
        }
    if isinstance(value, float) and not math.isfinite(value):
        raise TypeError(f"Unsupported structured value {value!r}: float must be finite")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported structured value {type(value)!r}")


def _plain_fields(value: Any, dump_options: dict[str, Any]) -> dict[str, Any]:
    if _is_pydantic_instance(value):
        data = value.model_dump(mode="python", **dump_options)
        return {str(key): _to_plain_data(item) for key, item in data.items()}

    if is_dataclass(value):
        return {field.name: _to_plain_data(getattr(value, field.name)) for field in fields(value)}

    raise TypeError(f"Unsupported structured value {type(value)!r}")


def _tracks_unset(value: Any) -> bool:
    return hasattr(type(value), "model_fields_set")


def _find_reading(value: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The first dump of a model that reads back whole, and how to read it.

    By default Pydantic writes a field's name and reads its alias, so an aliased field is lost.
    A dump that a union reads as another of its classes is kept only when no other does better."""
    in_another_class = None
    for dump_options, reading in (
        ({}, {}),
        (_BY_NAME, {"by_name": True}),
        (_BY_ALIAS, {"by_name": False}),
        ({}, {"by_name": False}),
    ):
        try:
            data = value.model_dump(mode="python", **dump_options)
            rebuilt = _validate_pydantic(type(value), data, **reading)
            unset = _list_unset(value, rebuilt, set())
            found = rebuilt.model_dump(mode="python", exclude_unset=True, **_BY_NAME)
            finds_each = found == value.model_dump(mode="python", **_BY_NAME)
            keeps_classes = _keeps_classes(value, rebuilt, set())
        except Exception:
            continue
        if finds_each:
            marks = {"unset": _to_plain_data(unset)} if unset else {}
            reads_back = dump_options, {**reading, **marks}
            if keeps_classes:
                return reads_back
            in_another_class = in_another_class or reads_back
    return in_another_class or ({}, {"by_name": False})


def _keeps_classes(value: Any, rebuilt: Any, seen: set[int]) -> bool:
    """Whether `rebuilt` holds a model or dataclass of the same class wherever `value` holds one."""
    if id(rebuilt) in seen:
        return True
    seen.add(id(rebuilt))
    classes = type(value), type(rebuilt)
    if classes[0] is not classes[1] and any(map(_structured_kind, classes)):
        return False
    items = _index_held(value)
    return all(
        _keeps_classes(items.get(place), item, seen)
        for place, item in _index_held(rebuilt).items()
        if not isinstance(item, _PLAIN_TYPES)
    )


def _list_unset(value: Any, rebuilt: Any, seen: set[int]) -> list[Any]:
    """The fields only `rebuilt` has set: [its own, [[place it holds a value, that value's], ...]].

    Raises ValueError where an extra field is read as a declared one, or hides one."""
    if id(rebuilt) in seen:
        return []
    seen.add(id(rebuilt))
    names: list[str] = []
    items, read = _index_held(value), _index_held(rebuilt)
    if _tracks_unset(value) and _tracks_unset(rebuilt):
        extra = (value.model_extra or {}).keys()
        if extra != (rebuilt.model_extra or {}).keys() or extra & type(value).model_fields.keys():
            raise ValueError("An extra field is read as a declared one, or hides one")
        names = sorted(rebuilt.model_fields_set - value.model_fields_set)
        read = {name: item for name, item in read.items() if name in rebuilt.model_fields_set}
    held = []
    for place, item in read.items():
        if not isinstance(item, _PLAIN_TYPES):
            unset = _list_unset(items.get(place), item, seen)
            held += [[place, unset]] if unset else []
    return [names, held] if names or held else []


def _mark_unset(rebuilt: Any, unset: list[Any]) -> None:
    if not unset:
        return
    names, held = unset
    items = _index_held(rebuilt) if held else {}
    for place, unset_there in held:
        _mark_unset(items.get(place), unset_there)
    if _tracks_unset(rebuilt):
        rebuilt.model_fields_set.difference_update(names)


def _index_held(value: Any) -> Mapping[Any, Any]:
    """What a model, dataclass, mapping or sequence holds, by field name, key or position."""
    if _tracks_unset(value):
        return {**vars(value), **(value.model_extra or {})}
    if isinstance(value, (list, tuple)):
        return dict(enumerate(value))
    if is_dataclass(type(value)):
        return {field.name: getattr(value, field.name, None) for field in fields(value)}
    return value if isinstance(value, Mapping) else {}


def _from_plain_data(value: Any, *, expected_type: Any | None = None) -> Any:
    if isinstance(value, Mapping) and MARKER in value:
        marker = value[MARKER]
        if marker == STRUCTURED_V1:
            nested_type = _load_type(value["type"], _structured_kind)
            if not _is_pydantic_type(nested_type):
                return _from_plain_data(value["data"], expected_type=nested_type)
            data = _from_plain_data(value["data"])
            rebuilt = _validate_pydantic(nested_type, data, by_name=value.get("by_name"))
            _mark_unset(rebuilt, _from_plain_data(value.get("unset", [])))
            return rebuilt
        if marker == DICT_V1:
            if get_origin(expected_type) is dict:
                return _from_generic(value, expected_type)
            return _decode_mapping(value["data"])
        if marker == BYTES_V1:
            return base64.b64decode(value["data"].encode("ascii"))
        if marker == PATH_V1:
            return Path(value["data"])
        if marker == DATETIME_V1:
            return _TEMPORAL_KINDS[value["kind"]].fromisoformat(value["data"])
        if marker == DECIMAL_V1:
            return Decimal(value["data"])
        if marker == UUID_V1:
            return UUID(value["data"])
        if marker == ENUM_V1:
            enum_type = _load_type(value["type"], _is_enum_type)
            return enum_type(_from_plain_data(value["data"]))
        if marker == TUPLE_V1:
            if get_origin(expected_type) is tuple:
                return _from_generic(value["data"], expected_type)
            return tuple(_from_plain_data(item) for item in value["data"])
        if marker == SET_V1:
            if get_origin(expected_type) is set:
                return _from_generic(value["data"], expected_type)
            return {_from_plain_data(item) for item in value["data"]}
        if marker == FROZENSET_V1:
            if get_origin(expected_type) is frozenset:
                return _from_generic(value["data"], expected_type)
            return frozenset(_from_plain_data(item) for item in value["data"])

    if expected_type is None:
        if isinstance(value, list):
            return [_from_plain_data(item) for item in value]
        if isinstance(value, dict):
            return {key: _from_plain_data(item) for key, item in value.items()}
        return value

    if expected_type in {Any, object}:
        return _from_plain_data(value)

    origin = get_origin(expected_type)
    if origin is not None:
        return _from_generic(value, expected_type)

    if _is_pydantic_type(expected_type):
        return _validate_pydantic(expected_type, _from_plain_data(value))

    if is_dataclass(expected_type) and isinstance(value, Mapping):
        return _build_dataclass(expected_type, value)

    if isinstance(expected_type, type) and issubclass(expected_type, Enum):
        return expected_type(_from_plain_data(value))

    if isinstance(value, list):
        return [_from_plain_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _from_plain_data(item) for key, item in value.items()}
    return value


def _from_generic(value: Any, expected_type: Any) -> Any:
    origin = get_origin(expected_type)
    args = get_args(expected_type)

    if origin is list:
        item_type = args[0] if args else Any
        return [_from_plain_data(item, expected_type=item_type) for item in value]

    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_from_plain_data(item, expected_type=args[0]) for item in value)
        if len(value) != len(args):
            raise ValueError(f"Expected tuple with {len(args)} items, got {len(value)} items")
        return tuple(
            _from_plain_data(item, expected_type=item_type) for item, item_type in zip(value, args)
        )

    if origin is set:
        item_type = args[0] if args else Any
        return {_from_plain_data(item, expected_type=item_type) for item in value}

    if origin is frozenset:
        item_type = args[0] if args else Any
        return frozenset(_from_plain_data(item, expected_type=item_type) for item in value)

    if origin is dict:
        key_type, value_type = args if len(args) == 2 else (Any, Any)
        if isinstance(value, Mapping) and value.get(MARKER) == DICT_V1:
            return _decode_mapping(value["data"], key_type=key_type, value_type=value_type)
        return {
            key: _from_plain_data(item, expected_type=value_type) for key, item in value.items()
        }

    if value is None:
        return value

    for option in args:
        if option is type(None) and value is None:
            return None

    for option in args:
        if option is type(None):
            continue
        try:
            return _from_plain_data(value, expected_type=option)
        except Exception:
            continue

    return value


def _build_dataclass(dataclass_type: type[Any], value: Mapping[str, Any]) -> Any:
    type_hints = get_type_hints(dataclass_type)
    init_kwargs: dict[str, Any] = {}
    non_init: dict[str, Any] = {}
    for field in fields(dataclass_type):
        if field.name not in value:
            continue
        field_type = type_hints.get(field.name, Any)
        decoded = _from_plain_data(value[field.name], expected_type=field_type)
        if field.init:
            init_kwargs[field.name] = decoded
        else:
            non_init[field.name] = decoded
    instance = _init_dataclass(dataclass_type, init_kwargs)
    for name, decoded in non_init.items():
        # object.__setattr__ so frozen dataclasses restore too; skipping these
        # fields silently reset post-init state on round-trip.
        object.__setattr__(instance, name, decoded)
    return instance


def _init_dataclass(dataclass_type: type[Any], init_kwargs: dict[str, Any]) -> Any:
    """A Pydantic dataclass takes a field by its alias, so one with aliases is validated by name."""
    pydantic_fields = getattr(dataclass_type, "__pydantic_fields__", {})
    if any(field.validation_alias for field in pydantic_fields.values()):
        from pydantic import TypeAdapter

        if _accepts_by_name(TypeAdapter.validate_python):
            return TypeAdapter(dataclass_type).validate_python(
                init_kwargs, strict=False, by_alias=False, by_name=True
            )
    return dataclass_type(**init_kwargs)


def _decode_mapping(
    items: list[Mapping[str, Any]],
    *,
    key_type: Any = Any,
    value_type: Any = Any,
) -> dict[Any, Any]:
    decoded: dict[Any, Any] = {}
    for item in items:
        key = _from_plain_data(item["key"], expected_type=key_type)
        value = _from_plain_data(item["value"], expected_type=value_type)
        decoded[key] = value
    return decoded


def _structured_kind(value_type: type[Any]) -> str | None:
    if _is_pydantic_type(value_type):
        return "pydantic"
    if is_dataclass(value_type):
        return "dataclass"
    return None


def _is_enum_type(value_type: type[Any]) -> bool:
    return issubclass(value_type, Enum)


def _is_pydantic_instance(value: Any) -> bool:
    return hasattr(value, "model_dump") and callable(value.model_dump)


def _is_pydantic_type(value_type: type[Any]) -> bool:
    return (hasattr(value_type, "model_validate") and callable(value_type.model_validate)) or (
        hasattr(value_type, "parse_obj") and callable(value_type.parse_obj)
    )


@lru_cache
def _accepts_by_name(validate: Callable[..., Any]) -> bool:
    """Whether a validation can be told which names to read, as Pydantic's can from 2.11 on."""
    return "by_name" in signature(validate).parameters


def _validate_pydantic(value_type: type[Any], value: Any, *, by_name: bool | None = None) -> Any:
    """Read fields by alias or name, by name alone, or in the type's default way (False)."""
    if hasattr(value_type, "model_validate") and callable(value_type.model_validate):
        if by_name is False or not _accepts_by_name(value_type.model_validate):
            return value_type.model_validate(value)
        return value_type.model_validate(value, by_alias=not by_name, by_name=True)
    return value_type.parse_obj(value)


def _type_path(value_type: type[Any]) -> str:
    if "<locals>" in value_type.__qualname__:
        raise TypeError(
            f"{value_type!r} is not importable. Structured cache values must use top-level classes."
        )
    return f"{value_type.__module__}:{value_type.__qualname__}"


def _load_type(type_path: str, is_expected: Callable[[type[Any]], object]) -> type[Any]:
    """The class a kept value names, chosen by whoever wrote it, if it is of the marker's kind."""
    module_name, qualname = type_path.split(":", 1)
    value: Any = import_module(module_name)
    for part in qualname.split("."):
        value = getattr(value, part)
    if not isinstance(value, type) or not is_expected(value):
        raise TypeError(f"{type_path!r} cannot be rebuilt from a cache entry of this kind")
    return value
