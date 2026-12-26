"""Regression tests for decorator boundaries and injective key normalization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from datetime import time as clock_time
from decimal import Decimal
from enum import Enum
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple, Optional, Union
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from hypercache import CacheMode, CacheService, MemoryStore, cached, use_cache_mode
from hypercache.keys import make_key, normalize


class Anchor:
    pass


def test_cache_mode_context_is_scoped_to_one_explicit_block():
    class Service:
        cache: CacheService | None

        def __init__(self):
            self.cache = CacheService(MemoryStore())
            self.calls = 0

        @cached(version="v1")
        def work(self, x: int) -> int:
            self.calls += 1
            return x * 2

    service = Service()

    with use_cache_mode(CacheMode.BYPASS):
        assert service.work(3) == 6
    assert service.work(3) == 6
    assert service.work(3) == 6
    assert service.calls == 2


def test_control_like_method_parameters_are_never_intercepted():
    class Service:
        cache: CacheService | None

        def __init__(self):
            self.cache = None

        @cached(version="v1")
        def work(self, _cache_mode: str, hypercache__skip_cache: bool) -> tuple[str, bool]:
            return _cache_mode, hypercache__skip_cache

    assert Service().work("method value", True) == ("method value", True)


def test_cache_enabled_after_first_call_is_picked_up():
    class Service:
        cache: CacheService | None

        def __init__(self):
            self.cache = None
            self.calls = 0

        @cached(version="v1")
        def work(self, x: int) -> int:
            self.calls += 1
            return x * 2

    service = Service()
    service.work(3)
    service.work(3)
    assert service.calls == 2

    service.cache = CacheService(MemoryStore())
    service.work(3)
    service.work(3)
    assert service.calls == 3


def test_nested_plain_function_is_rejected_at_decoration_time():
    with pytest.raises(TypeError, match="instance methods"):

        @cached(version="v1")
        def loose(self, x: int) -> int:
            return x


def test_module_level_function_rejected_at_decoration_time():
    namespace = {"cached": cached}

    with pytest.raises(TypeError, match="module-level"):
        exec(
            "@cached(version='v1')\ndef loose(self, value):\n    return value",
            namespace,
        )


def test_staticmethod_rejected_at_decoration_time():
    with pytest.raises(TypeError, match="instance methods only"):

        class Service:
            cache: CacheService | None = None

            @cached(version="v1")
            @staticmethod
            def work(x: int) -> int:
                return x


def test_exclude_names_validated_at_decoration_time():
    with pytest.raises(TypeError, match="no_such_arg"):

        class Service:
            cache: CacheService | None = None

            @cached(version="v1", exclude=frozenset({"no_such_arg"}))
            def work(self, x: int) -> int:
                return x


class Color(Enum):
    RED = "red"
    BLUE = "blue"


def test_common_stdlib_types_produce_deterministic_keys():
    values = [
        datetime(2026, 7, 11, tzinfo=timezone.utc),
        date(2026, 7, 11),
        Decimal("1.50"),
        UUID("12345678-1234-5678-1234-567812345678"),
        frozenset({2, 1}),
        Color.RED,
    ]

    for value in values:
        assert make_key({"value": value}) == make_key({"value": value})


def test_int_and_str_dict_keys_produce_distinct_cache_keys():
    assert make_key({"data": {1: "a"}}) != make_key({"data": {"1": "a"}})
    assert make_key({"data": {None: "a"}}) != make_key({"data": {"None": "a"}})


def test_user_mappings_cannot_imitate_internal_type_tags():
    imitated_path = {"__hypercache_type__": "path", "value": "cache"}

    assert make_key({"value": Path("cache")}) != make_key({"value": imitated_path})


@pytest.mark.parametrize(
    ("typed", "plain"),
    [
        (Path("cache"), "cache"),
        (datetime(2026, 7, 11, 12, 30), "2026-07-11T12:30:00"),
        (date(2026, 7, 11), "2026-07-11"),
        (clock_time(12, 30), "12:30:00"),
        (Decimal("1.50"), "1.50"),
        (
            UUID("12345678-1234-5678-1234-567812345678"),
            "12345678-1234-5678-1234-567812345678",
        ),
        ((1, 2), [1, 2]),
        ({1, 2}, [1, 2]),
        (frozenset({1, 2}), {1, 2}),
        (Anchor, f"{Anchor.__module__}.{Anchor.__qualname__}"),
    ],
)
def test_typed_inputs_do_not_collide_with_equal_looking_values(typed, plain):
    assert make_key({"value": typed}) != make_key({"value": plain})


def test_normalize_rejects_hidden_cache_key_conventions():
    class HiddenConvention:
        def cache_key(self):
            return "implicit"

    with pytest.raises(TypeError, match="inputs=|config="):
        normalize(HiddenConvention())


class Filter(BaseModel):
    name: str


class DateFilter(Filter):
    since: int


class TwinFilter(BaseModel):
    name: str


@dataclass
class Sort:
    by: str


@dataclass
class SortWithin(Sort):
    group: str


class Celsius(NamedTuple):
    degrees: int


class Fahrenheit(NamedTuple):
    degrees: int


class Search(BaseModel):
    filter: Optional[Filter] = None
    either: Union[Filter, TwinFilter, None] = None
    listed: list[Filter] = []
    named: dict[str, Filter] = {}
    sort: Optional[Sort] = None
    anything: Any = None
    tenant: str = Field("nobody", exclude=True)
    token: str = "none"

    @field_serializer("token")
    def mask(self, token: str) -> str:
        return "***"


class OpenSize(BaseModel):
    model_config = ConfigDict(extra="allow")
    size: int = Field(alias="maxSize")


class Folder(BaseModel):
    name: str
    parent: Optional[Folder] = Field(None, exclude=True, repr=False)
    children: list[Folder] = []

    def add(self, name: str) -> Folder:
        child = Folder(name=name, parent=self)
        self.children.append(child)
        return child


class Asker:
    cache: CacheService | None

    def __init__(self) -> None:
        self.cache = CacheService(MemoryStore())
        self.asked: list[Any] = []

    @cached()
    def ask(self, request: Any) -> int:
        self.asked.append(request)
        return len(self.asked)


DAY_1, DAY_2 = (DateFilter(name="day", since=since) for since in (1, 2))


@pytest.mark.parametrize(
    ("one", "other"),
    [
        pytest.param(Search(filter=DAY_1), Search(filter=DAY_2), id="a field of a subclass"),
        pytest.param(
            Search(filter=DAY_1), Search(filter=Filter(name="day")), id="a subclass and its base"
        ),
        pytest.param(Search(listed=[DAY_1]), Search(listed=[DAY_2]), id="a subclass in a list"),
        pytest.param(
            Search(named={"a": DAY_1}), Search(named={"a": DAY_2}), id="a subclass in a dict"
        ),
        pytest.param(
            Search(sort=SortWithin(by="day", group="a")),
            Search(sort=SortWithin(by="day", group="b")),
            id="a dataclass subclass",
        ),
        pytest.param(Search(tenant="a"), Search(tenant="b"), id="an excluded field"),
        pytest.param(
            Search(anything=Search(tenant="a")),
            Search(anything=Search(tenant="b")),
            id="an excluded field further down",
        ),
        pytest.param(Search(token="a"), Search(token="b"), id="a field its serializer masks"),
        pytest.param(
            Search(either=Filter(name="day")),
            Search(either=TwinFilter(name="day")),
            id="two classes with the same fields",
        ),
        pytest.param(
            Search(anything=Filter(name="day")),
            Search(anything={"name": "day"}),
            id="a model and the dict it dumps to",
        ),
        pytest.param(
            OpenSize(maxSize=1, size=7),
            OpenSize(maxSize=2, size=7),
            id="a field behind an extra field of its name",
        ),
        pytest.param(Celsius(20), Fahrenheit(20), id="two named tuples"),
        pytest.param(Celsius(20), (20,), id="a named tuple and a tuple"),
        pytest.param(
            Search(anything=Celsius(20)), Search(anything=Fahrenheit(20)), id="named tuples held"
        ),
        pytest.param(
            Folder(name="a").add("leaf"), Folder(name="b").add("leaf"), id="a link to its holder"
        ),
    ],
)
def test_arguments_that_differ_anywhere_are_answered_apart(one, other):
    asker = Asker()

    assert [asker.ask(one), asker.ask(other)] == [1, 2]
    assert [asker.ask(one), asker.ask(other)] == [1, 2]


def test_equal_arguments_built_apart_share_one_answer():
    asker = Asker()
    for _ in range(2):
        day = DateFilter(name="day", since=1)
        asker.ask(Search(filter=day, tenant="a", anything=Celsius(20)))
        root = Folder(name="root")
        root.add("first")
        asker.ask(root.add("second"))

    assert len(asker.asked) == 2


def test_a_model_whose_dump_leaves_nothing_out_keeps_the_key_it_had():
    assert normalize(Filter(name="day")) == {
        "__hypercache_type__": "pydantic",
        "type": f"{__name__}.Filter",
        "value": {"__hypercache_type__": "mapping", "value": [["name", "day"]]},
    }


class Matrix:
    def __init__(self, *rows: int) -> None:
        self.rows = rows


class HoldsMatrix(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    written: Matrix
    left_out: Optional[Matrix] = Field(None, exclude=True)

    @field_serializer("written")
    def write(self, matrix: Matrix) -> list[int]:
        return list(matrix.rows)


def test_an_unsupported_value_is_keyed_by_what_its_serializer_writes():
    asker = Asker()
    for rows in (1, 1, 2):
        asker.ask(HoldsMatrix(written=Matrix(rows)))

    assert len(asker.asked) == 2


def test_an_unsupported_value_the_dump_leaves_out_is_refused():
    with pytest.raises(TypeError, match="Unsupported cache value"):
        normalize(HoldsMatrix(written=Matrix(1), left_out=Matrix(2)))


class Document(BaseModel):
    text: str

    @cached_property
    def length(self) -> int:
        return len(self.text)


def test_reading_a_cached_property_leaves_the_key_as_it_was():
    document = Document(text="hello")
    key = make_key({"document": document})
    assert document.length == 5

    assert make_key({"document": document}) == key
