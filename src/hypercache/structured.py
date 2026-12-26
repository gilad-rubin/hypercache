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
        return {
            MARKER: STRUCTURED_V1,
            "kind": kind,
            "type": _type_path(type(value)),
            **(_plain_model(value) if _tracks_unset(value) else {"data": _plain_fields(value)}),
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


def _plain_fields(value: Any) -> Any:
    if _is_pydantic_instance(value):
        return _plain_items(value.model_dump(mode="python"))

    if _is_namedtuple_type(type(value)):
        return [_to_plain_data(item) for item in value]

    if is_dataclass(value):
        return {field.name: _to_plain_data(getattr(value, field.name)) for field in fields(value)}

    raise TypeError(f"Unsupported structured value {type(value)!r}")


def _plain_items(items: Mapping[Any, Any]) -> dict[str, Any]:
    return {str(key): _to_plain_data(item) for key, item in items.items()}


def _tracks_unset(value: Any) -> bool:
    return hasattr(type(value), "model_fields_set")


def _plain_model(value: Any) -> dict[str, Any]:
    """The first form of a model that reads back whole, and how to read it.

    By default Pydantic writes a field's name and reads its alias, so an aliased field is lost.
    It also writes a field as the class the field declares, so when no dump gives back every class,
    each field is kept as a value of its own."""
    for dump_options, reading in (
        ({}, {}),
        (_BY_NAME, {"by_name": True}),
        (_BY_ALIAS, {"by_name": False}),
        ({}, {"by_name": False}),
    ):
        try:
            data = value.model_dump(mode="python", **dump_options)
            marks = _check_reading(value, data, reading)
        except Exception:
            continue
        return {"data": _plain_items(data), **reading, **marks}

    data, reading = _plain_items(_index_held(value)), {"by_name": True}
    try:
        marks = _check_reading(value, _from_plain_data(data), reading, has_marks=True)
    except Exception as error:
        raise TypeError(
            f"{type(value)!r} does not read back as it was from the fields its dump keeps"
        ) from error
    return {"data": data, **reading, **marks}


def _check_reading(
    value: Any, data: Any, reading: dict[str, Any], *, has_marks: bool = False
) -> dict[str, Any]:
    """How to mark the fields `value` left unset; raises if `data` reads as another value.

    A field left unset was not read from `data`, unless what it holds `has_marks` of its own."""
    rebuilt = _validate_pydantic(type(value), data, **reading)
    unset = _list_unset(value, rebuilt, set())
    if has_marks and not data.keys() <= rebuilt.model_fields_set:
        raise ValueError("A field is not read by its name")
    if _dump_by_name(rebuilt, exclude_unset=not has_marks) != _dump_by_name(value):
        raise ValueError("A field reads back with another value")
    if not _keeps_classes(value, rebuilt, set()):
        raise ValueError("A field reads back in another class")
    return {"unset": _to_plain_data(unset)} if unset else {}


def _dump_by_name(value: Any, *, exclude_unset: bool = False) -> Any:
    """Asks Pydantic itself, since a class's own `model_dump` may take no options."""
    return type(value).__pydantic_serializer__.to_python(
        value, mode="python", exclude_unset=exclude_unset, **_BY_NAME
    )


def _keeps_classes(value: Any, rebuilt: Any, seen: set[int]) -> bool:
    """Whether `rebuilt` holds a value of the same structured class wherever `value` holds one."""
    if id(rebuilt) in seen:
        return True
    seen.add(id(rebuilt))
    classes = type(value), type(rebuilt)
    if classes[0] is not classes[1] and any(map(_structured_kind, classes)):
        return False
    items, read = _index_held(value), _index_held(rebuilt)
    held = [(items.get(place), item) for place, item in read.items()]
    if isinstance(value, Mapping):
        held += zip(items, read)
    return all(
        _keeps_classes(item, item_read, seen)
        for item, item_read in held
        if not (isinstance(item, _PLAIN_TYPES) and isinstance(item_read, _PLAIN_TYPES))
    )


def _list_unset(value: Any, rebuilt: Any, seen: set[int]) -> list[Any]:
    """The fields only `rebuilt` has set: [its own, [[place it holds a value, that value's], ...]].

    Raises ValueError where an extra field is read as a declared one, or hides one that is lost."""
    if id(rebuilt) in seen:
        return []
    seen.add(id(rebuilt))
    names: list[str] = []
    items, read = _index_held(value), _index_held(rebuilt)
    if _tracks_unset(value) and _tracks_unset(rebuilt):
        extra = (value.model_extra or {}).keys()
        hidden = extra & type(value).model_fields.keys()
        if extra != (rebuilt.model_extra or {}).keys() or any(
            vars(value).get(name) != vars(rebuilt).get(name) for name in hidden
        ):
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
    """What a model, dataclass, mapping or sequence holds, by field name, key or position.

    A field that a model's dump always leaves out is left out here too."""
    if _tracks_unset(value):
        kept = {
            name: vars(value)[name]
            for name, field in type(value).model_fields.items()
            if name in vars(value) and not _is_left_out(field, vars(value)[name])
        }
        return {**kept, **(value.model_extra or {})}
    if isinstance(value, (list, tuple)):
        return dict(enumerate(value))
    if is_dataclass(type(value)):
        return {field.name: getattr(value, field.name, None) for field in fields(value)}
    return value if isinstance(value, Mapping) else {}


def _is_left_out(field: Any, item: Any) -> bool:
    exclude_if = getattr(field, "exclude_if", None)
    return field.exclude is True or (exclude_if is not None and exclude_if(item))


def _from_plain_data(value: Any, *, expected_type: Any | None = None) -> Any:
    if isinstance(value, Mapping) and MARKER in value:
        marker = value[MARKER]
        if marker == STRUCTURED_V1:
            nested_type = _load_type(value["type"], _structured_kind)
            if _is_namedtuple_type(nested_type):
                return nested_type._make(_from_plain_data(item) for item in value["data"])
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
    if _is_namedtuple_type(value_type):
        return "namedtuple"
    return None


def _is_enum_type(value_type: type[Any]) -> bool:
    return issubclass(value_type, Enum)


def _is_namedtuple_type(value_type: type[Any]) -> bool:
    return issubclass(value_type, tuple) and hasattr(value_type, "_fields")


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
    type_path = f"{value_type.__module__}:{value_type.__qualname__}"
    found = _find_type(type_path)
    if getattr(found, "__qualname__", None) != value_type.__qualname__:
        raise TypeError(f"{value_type!r} is not importable as {type_path!r}")
    return type_path


def _load_type(type_path: str, is_expected: Callable[[type[Any]], object]) -> type[Any]:
    """The class a kept value names, chosen by whoever wrote it, if it is of the marker's kind."""
    value = _find_type(type_path)
    if not isinstance(value, type) or not is_expected(value):
        raise TypeError(f"{type_path!r} cannot be rebuilt from a cache entry of this kind")
    return value


def _find_type(type_path: str) -> Any:
    module_name, qualname = type_path.split(":", 1)
    value: Any = import_module(module_name)
    for part in qualname.split("."):
        value = getattr(value, part, None)
    return value
