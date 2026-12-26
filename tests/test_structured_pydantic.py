from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from itertools import count
from pathlib import Path
from typing import Any, Generic, Literal, NamedTuple, Optional, TypeVar, Union

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_serializer,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic.dataclasses import dataclass as pydantic_dataclass

from hypercache import (
    CachePolicy,
    CacheService,
    DiskCacheStore,
    cached,
    deserialize_structured_value,
    serialize_structured_value,
)


class ParsedAnswer(BaseModel):
    answer: str
    confidence: float


class Tone(Enum):
    WARM = "warm"


class RichParsedAnswer(BaseModel):
    path: Path
    tone: Tone
    blob: bytes


class ModelService:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.calls = 0

    @cached(
        version="model:v1",
        policy=CachePolicy(),
        serialize=serialize_structured_value,
        deserialize=deserialize_structured_value,
    )
    def answer(self, prompt: str) -> ParsedAnswer:
        self.calls += 1
        return ParsedAnswer(answer=f"{prompt}:{self.calls}", confidence=0.9)


class RichModelService:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.calls = 0

    @cached(
        version="model:rich:v1",
        policy=CachePolicy(),
        serialize=serialize_structured_value,
        deserialize=deserialize_structured_value,
    )
    def answer(self, prompt: str) -> RichParsedAnswer:
        self.calls += 1
        return RichParsedAnswer(
            path=Path("answers") / f"{prompt}.json",
            tone=Tone.WARM,
            blob=f"{prompt}:{self.calls}".encode("utf-8"),
        )


def test_pydantic_values_round_trip_through_disk_cache(tmp_path):
    service = ModelService(CacheService(DiskCacheStore(tmp_path / "cache")))

    first = service.answer("hello")
    second = service.answer("hello")

    assert isinstance(first, ParsedAnswer)
    assert second == first
    assert service.calls == 1


def test_pydantic_values_preserve_python_types_through_disk_cache(tmp_path):
    service = RichModelService(CacheService(DiskCacheStore(tmp_path / "cache")))

    first = service.answer("hello")
    second = service.answer("hello")

    assert isinstance(second.path, Path)
    assert isinstance(second.tone, Tone)
    assert isinstance(second.blob, bytes)
    assert second == first
    assert service.calls == 1


READS = count(1)


class Total(BaseModel):
    amount: float = Field(alias="totalAmount")


class Limit(BaseModel):
    size: int = Field(1, alias="maxSize")
    unit: Optional[str] = Field(None, alias="unitName")


class StrictLimit(Limit):
    model_config = ConfigDict(extra="forbid", strict=True)


class OpenLimit(Limit):
    model_config = ConfigDict(extra="allow")


class OpenSize(BaseModel):
    model_config = ConfigDict(extra="allow")
    size: int = Field(1, alias="maxSize")


class ReadUnderAnotherName(BaseModel):
    size: int = Field(1, validation_alias="maxSize")
    unit: str = Field("kg", validation_alias="in", serialization_alias="out")
    label: str = Field("none", validation_alias=AliasChoices("labelText", "text"))


class Generated(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel)
    page_count: int
    page_size: int = 10


class CrossedNames(BaseModel):
    """Each field but one is read by a name, or a place, that is another field's own."""

    name: str = Field(alias="title")
    title: str = Field(alias="heading")
    first: str = Field("none", validation_alias=AliasPath("parts", 0))
    parts: list[str] = []


class BesideAChangingField(BaseModel):
    size: int = Field(1, alias="maxSize")

    @computed_field
    @property
    def reads(self) -> int:
        return next(READS)


class SavedByAlias(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)
    size: int = Field(1, alias="maxSize")


class SavedUnderOneKey(BaseModel):
    """Two fields write one key when aliases are written."""

    model_config = ConfigDict(serialize_by_alias=True)
    size: int = Field(1, alias="text")
    text: str = Field("none", validation_alias="noteText")


class SavedByItsOwnDump(BaseModel):
    size: int = Field(1, alias="maxSize")

    def model_dump(self, **options: Any) -> dict[str, Any]:
        return super().model_dump(by_alias=True, **options)


class SavedByItsOwnSerializer(BaseModel):
    size: int = Field(1, alias="maxSize")

    @model_serializer
    def write(self) -> dict[str, int]:
        return {"maxSize": self.size}


class HoldsOneSavedByAlias(BaseModel):
    name: str = Field(alias="fullName")
    limit: Limit

    @field_serializer("limit")
    def write_limit(self, limit: Limit) -> dict[str, Any]:
        return limit.model_dump(by_alias=True)


class Step(BaseModel):
    kind: Literal["step"] = Field(alias="type")
    limit: Limit


class Note(BaseModel):
    kind: Literal["note"] = Field(alias="type")
    text: str = Field(alias="noteText")


class SizeUnderAlias(BaseModel):
    size: int = Field(alias="maxSize")


class Size(BaseModel):
    size: int


class MaxSize(Size):
    size: int = Field(alias="maxSize")


@pydantic_dataclass
class SizeDataclass:
    size: int


class EitherSize(BaseModel):
    """Only an alias tells apart the classes that a field takes."""

    plain: list[Union[SizeUnderAlias, Size]] = []
    base: Union[Size, MaxSize, None] = None
    mapping: Union[SizeUnderAlias, dict, None] = None
    keyed: Union[SizeUnderAlias, dict[Literal["size"], int], None] = None
    in_dataclass: Union[SizeUnderAlias, SizeDataclass, None] = None


class EitherSizeWrittenAs(BaseModel):
    held: Union[SizeUnderAlias, Size] = Field(serialization_alias="writtenAs")


class TwinSize(BaseModel):
    size: int


class HoldsATwin(BaseModel):
    """Nothing tells its classes apart."""

    name: str = Field(alias="fullName")
    held: Union[Size, TwinSize]


class Branch(BaseModel):
    """Its dump leaves out the way back up, which validation puts back."""

    name: str = Field(alias="branchName")
    parent: Optional[Branch] = Field(None, exclude=True, repr=False)
    children: list[Branch] = []

    @model_validator(mode="after")
    def link(self) -> Branch:
        for child in self.children:
            child.parent = self
        return self


@dataclass
class Held:
    limit: Limit


@pydantic_dataclass
class AliasedDataclass:
    size: int = Field(1, alias="maxSize")


@pydantic_dataclass(config=ConfigDict(strict=True))
class StrictAliasedDataclass(AliasedDataclass):
    pass


class Plan(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel)
    main_total: Total
    by_name: dict[str, Limit] = {}
    in_order: list[Union[Step, Note]] = []
    in_pair: tuple[Limit, Total]
    in_dataclass: Held
    aliased_dataclass: AliasedDataclass


def make_plan() -> Plan:
    return Plan(
        mainTotal=Total(totalAmount=9.5),
        byName={"a": Limit(maxSize=7)},
        inOrder=[Step(type="step", limit=Limit(unitName=None)), Note(type="note", noteText="hi")],
        inPair=(Limit(), Total(totalAmount=2)),
        inDataclass=Held(Limit(maxSize=8)),
        aliasedDataclass=AliasedDataclass(maxSize=6),
    )


def keep_and_read(value: Any) -> Any:
    kept = json.dumps(serialize_structured_value(value))
    return deserialize_structured_value(json.loads(kept))


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Total(totalAmount=9.5), id="required"),
        pytest.param(Limit(maxSize=7), id="optional"),
        pytest.param(StrictLimit(maxSize=7), id="extra fields forbidden"),
        pytest.param(OpenLimit(maxSize=7, colour="red"), id="extra fields kept"),
        pytest.param(OpenSize(size=7), id="an extra field with a field's name"),
        pytest.param(OpenSize(maxSize=3, size=7), id="a field and an extra field of its name"),
        pytest.param(
            ReadUnderAnotherName(**{"maxSize": 7, "in": "lb", "text": "t"}),
            id="read and written by different names",
        ),
        pytest.param(Generated(pageCount=7, pageSize=3), id="alias generator"),
        pytest.param(
            CrossedNames(title="N", heading="T", parts=["a", "b"]), id="another field's own name"
        ),
        pytest.param(BesideAChangingField(maxSize=7), id="beside a computed field that changes"),
        pytest.param(SavedByAlias(maxSize=7), id="saved by alias"),
        pytest.param(SavedUnderOneKey(text=7, noteText="t"), id="two fields saved under one key"),
        pytest.param(SavedByItsOwnDump(maxSize=7), id="saved by alias by its own dump"),
        pytest.param(SavedByItsOwnSerializer(maxSize=7), id="saved by alias by its own serializer"),
        pytest.param(
            HoldsOneSavedByAlias(fullName="n", limit=Limit(maxSize=7)),
            id="holds one saved by alias",
        ),
        pytest.param(make_plan(), id="nested"),
        pytest.param(
            EitherSize(plain=[Size(size=7), SizeUnderAlias(maxSize=7)]),
            id="in a union with a plain class",
        ),
        pytest.param(EitherSize(base=MaxSize(maxSize=7)), id="in a union with its base class"),
        pytest.param(EitherSize(mapping={"size": 7}), id="in a union with a dict"),
        pytest.param(
            EitherSize(keyed=SizeUnderAlias(maxSize=7)), id="in a union with a dict of its fields"
        ),
        pytest.param(
            EitherSize(in_dataclass=SizeDataclass(size=7)), id="in a union with a dataclass"
        ),
        pytest.param(
            EitherSizeWrittenAs(held=Size(size=7)), id="in a union written under another name"
        ),
        pytest.param([Total(totalAmount=1), Limit(maxSize=7)], id="in a list"),
        pytest.param(Held(Limit(maxSize=7)), id="in a dataclass"),
        pytest.param(AliasedDataclass(maxSize=7), id="pydantic dataclass"),
        pytest.param(StrictAliasedDataclass(maxSize=7), id="strict pydantic dataclass"),
    ],
)
def test_a_field_with_an_alias_reads_back_as_it_was_saved(value):
    assert keep_and_read(value) == value


def test_a_class_nothing_tells_apart_does_not_lose_the_fields_beside_it():
    rebuilt = keep_and_read(HoldsATwin(fullName="n", held=TwinSize(size=7)))

    assert (rebuilt.name, rebuilt.held.size) == ("n", 7)


class Answer(BaseModel):
    text: str
    limit: Limit = Limit()
    note: Optional[str] = None
    tags: list[str] = []
    number: int = Field(default_factory=count(1).__next__)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Answer(text="a"), id="defaults"),
        pytest.param(Answer(text="a", note=None, tags=[]), id="set to the default"),
        pytest.param(Answer(text="a", limit=Limit(unitName=None)), id="in a field"),
        pytest.param(make_plan(), id="in containers and a dataclass"),
        pytest.param(OpenLimit(colour="red"), id="beside an extra field"),
    ],
)
def test_a_field_left_unset_reads_back_unset(value):
    rebuilt = keep_and_read(value)

    assert rebuilt == value
    assert rebuilt.model_fields_set == value.model_fields_set
    assert rebuilt.model_dump(exclude_unset=True) == value.model_dump(exclude_unset=True)


def test_a_model_that_links_back_to_its_holder_reads_back():
    tree = Branch(branchName="root", children=[Branch(branchName="leaf")])

    rebuilt = keep_and_read(tree)

    assert rebuilt.children[0].name == "leaf"
    assert rebuilt.children[0].parent is rebuilt


TODAY = {"day": "monday"}


class Dated(BaseModel):
    day: str = Field(default_factory=lambda: TODAY["day"], alias="dayName")


def test_a_default_that_changes_later_does_not_replace_the_saved_value(monkeypatch):
    kept = serialize_structured_value(Dated())

    monkeypatch.setitem(TODAY, "day", "tuesday")

    assert deserialize_structured_value(kept).day == "monday"


class Unit(BaseModel, frozen=True):
    name: str = "kg"
    scale: int = 1


KILOGRAM = Unit(name="kg")


class Weighed(BaseModel):
    amount: int
    unit: Unit = Field(KILOGRAM, exclude=True)


def test_reading_an_entry_leaves_a_default_that_models_share_as_it_was():
    keep_and_read(Weighed(amount=1, unit=Unit(scale=2)))

    assert KILOGRAM.model_fields_set == {"name"}


def test_an_unset_field_keeps_a_value_that_was_changed_in_place():
    answer = Answer(text="a")
    answer.tags.append("late")

    rebuilt = keep_and_read(answer)

    assert rebuilt.tags == ["late"]
    assert "tags" not in rebuilt.model_fields_set


def test_a_model_an_earlier_version_reads_back_is_kept_as_that_version_kept_it():
    assert serialize_structured_value(Unit(name="g", scale=1000)) == {
        "__hypercache__": "structured:v1",
        "kind": "pydantic",
        "type": f"{__name__}:Unit",
        "data": {"name": "g", "scale": 1000},
    }


@pytest.mark.parametrize("data", [{"size": 7, "unit": None}, {"maxSize": 7, "unitName": None}])
def test_an_entry_from_an_earlier_version_reads_back_by_name_or_alias(data):
    kept = serialize_structured_value(Limit(maxSize=7))
    earlier = {key: kept[key] for key in ("__hypercache__", "kind", "type")}

    assert deserialize_structured_value({**earlier, "data": data}) == Limit(maxSize=7)


class PlanService:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.calls = 0

    @cached(version="plan:v1", structured=True)
    def plan(self, prompt: str) -> Plan:
        self.calls += 1
        return make_plan()


def test_a_cached_aliased_model_is_computed_once(tmp_path):
    writer = PlanService(CacheService(DiskCacheStore(tmp_path / "cache")))
    first = writer.plan("hello")
    writer.cache.close()
    reader = PlanService(CacheService(DiskCacheStore(tmp_path / "cache")))

    second = reader.plan("hello")

    assert (writer.calls, reader.calls) == (1, 0)
    assert second.model_dump(exclude_unset=True) == first.model_dump(exclude_unset=True)


class Point(NamedTuple):
    x: int
    y: Any = 0


@dataclass
class Mark:
    label: str


@dataclass
class DatedMark(Mark):
    day: int
    at: tuple = ()


class Shape(BaseModel):
    name: str = "shape"
    owner: str = Field("nobody", exclude=True)


class Circle(Shape):
    radius: float = Field(alias="r")


class Ring(Circle):
    hole: Shape
    note: Optional[str] = None


class Drawing(BaseModel):
    title: str = Field("untitled", alias="drawingTitle")
    main: Optional[Shape] = None
    others: list[Shape] = []
    by_name: dict[str, Shape] = {}
    mark: Optional[Mark] = None
    anything: Any = None
    origin: Optional[Point] = None


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Drawing(drawingTitle="t", main=Circle(r=2)), id="a subclass in a field"),
        pytest.param(Drawing(others=[Shape(), Circle(r=2)]), id="a subclass in a list"),
        pytest.param(Drawing(by_name={"a": Circle(r=2)}), id="a subclass in a dict"),
        pytest.param(Drawing(main=Ring(r=2, hole=Circle(r=1))), id="a subclass in a subclass"),
        pytest.param(Drawing(mark=DatedMark("a", 1)), id="a dataclass subclass"),
        pytest.param(Drawing(anything=[Circle(r=2)]), id="a model in a field of any type"),
        pytest.param(HoldsATwin(fullName="n", held=TwinSize(size=7)), id="a union of twins"),
        pytest.param(Held(StrictLimit(maxSize=7)), id="a subclass in a dataclass"),
        pytest.param(Point(1, 2), id="a named tuple"),
        pytest.param([Point(1, Point(2, Circle(r=2)))], id="named tuples in one another"),
        pytest.param({Point(1, 2): "a"}, id="a named tuple as a key"),
        pytest.param(DatedMark("a", 1, at=Point(1, 2)), id="a named tuple in a dataclass"),
        pytest.param(Drawing(origin=Point(1, 2)), id="a named tuple in its own field"),
        pytest.param(Drawing(anything=Point(1, 2)), id="a named tuple in a field of any type"),
        pytest.param(Drawing(anything={Point(1, 2): 3}), id="a named tuple as a key in a field"),
        pytest.param(Drawing(anything=(1, 2)), id="a plain tuple"),
    ],
)
def test_every_value_reads_back_in_its_own_class(value):
    assert repr(keep_and_read(value)) == repr(value)


def test_a_subclass_reads_back_with_the_same_fields_unset():
    ring = keep_and_read(Drawing(main=Ring(r=2, hole=Shape()))).main

    assert ring.model_fields_set == {"radius", "hole"}
    assert ring.hole.model_fields_set == set()


class Twig(Branch):
    leaves: int


def test_keeping_a_subclass_leaves_the_callers_value_as_it_was():
    tree = Branch(branchName="root", children=[Twig(branchName="twig", leaves=3)])

    rebuilt = keep_and_read(tree)

    assert rebuilt.children[0].leaves == 3
    assert rebuilt.children[0].parent is rebuilt
    assert tree.children[0].parent is tree


def test_a_field_left_out_of_the_dump_is_never_written():
    kept = serialize_structured_value(Drawing(main=Circle(r=2, owner="a secret")))

    assert "a secret" not in json.dumps(kept)
    assert deserialize_structured_value(kept).main.owner == "nobody"


class NeedsWhatItLeavesOut(BaseModel):
    name: str
    token: str = Field(exclude=True)


class Changes(BaseModel):
    """Reading it back changes it."""

    size: int

    @model_validator(mode="after")
    def grow(self) -> Changes:
        self.__dict__["size"] += 1
        return self


Element = TypeVar("Element")


class Page(BaseModel, Generic[Element]):
    items: list[Element]


class HoldsPage(BaseModel):
    page: Page[int]


def make_unreadable() -> dict[str, Any]:
    class Local(NamedTuple):
        x: int

    return {
        "a required field left out": NeedsWhatItLeavesOut(name="a", token="t"),
        "changed by reading": Changes(size=1),
        "a generic class made in a function": Page[str](items=["a"]),
        "a named tuple made in a function": Local(1),
    }


@pytest.mark.parametrize("name", make_unreadable())
def test_a_value_that_cannot_read_back_is_answered_and_not_kept(name, caplog):
    value = make_unreadable()[name]

    class Service:
        cache: CacheService | None

        def __init__(self) -> None:
            self.cache = CacheService.memory()

        @cached(structured=True)
        def make(self) -> Any:
            return value

    service = Service()

    assert service.make() is value
    assert service.make() is value
    assert list(service.cache._store.items()) == []
    assert "NOT cached" in caplog.text


def test_a_generic_model_inside_another_reads_back():
    value = HoldsPage(page=Page[int](items=[1]))

    assert keep_and_read(value) == value
