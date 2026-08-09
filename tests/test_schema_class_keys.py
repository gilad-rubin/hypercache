"""Regression tests pinning how a schema CLASS argument keys itself.

Structured generation passes the target schema as an argument
(``generate_structured(prompt, schema)``). Default input capture keys a class
argument by its qualified name — plus its ``model_json_schema()`` when it is a
Pydantic model — so two calls differing only in schema occupy two cache entries
instead of colliding on one. Explicit ``inputs=`` still wins: this is a
default, not an override.
"""

from __future__ import annotations

from pydantic import BaseModel, create_model

from hypercache import CachePolicy, CacheService, MemoryStore, cached
from hypercache.keys import make_key, normalize


class Answer(BaseModel):
    text: str


class Score(BaseModel):
    value: int


class PlainSchema:
    pass


def _prompt_only(self, prompt: str, schema: type) -> dict:
    return {"prompt": prompt}


class StructuredLLM:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.calls = 0

    @cached(version="structured:v1", policy=CachePolicy())
    def generate_structured(self, prompt: str, schema: type) -> str:
        self.calls += 1
        return schema.__name__


class PromptOnlyLLM:
    cache: CacheService | None

    def __init__(self, cache: CacheService) -> None:
        self.cache = cache
        self.calls = 0

    @cached(version="structured:v1", policy=CachePolicy(), inputs=_prompt_only)
    def generate_structured(self, prompt: str, schema: type) -> str:
        self.calls += 1
        return schema.__name__


def test_two_schema_classes_occupy_two_cache_entries():
    llm = StructuredLLM(CacheService(MemoryStore()))

    answer_key = StructuredLLM.generate_structured.key_for(llm, "hello", Answer)
    score_key = StructuredLLM.generate_structured.key_for(llm, "hello", Score)
    assert answer_key != score_key

    assert llm.generate_structured("hello", Answer) == "Answer"
    assert llm.generate_structured("hello", Score) == "Score"
    assert llm.calls == 2

    assert llm.generate_structured("hello", Answer) == "Answer"
    assert llm.generate_structured("hello", Score) == "Score"
    assert llm.calls == 2


def test_same_named_models_with_different_fields_do_not_collide():
    narrow = create_model("Answer", text=(str, ...))
    wide = create_model("Answer", text=(str, ...), score=(int, ...))

    narrow_name = f"{narrow.__module__}.{narrow.__qualname__}"
    wide_name = f"{wide.__module__}.{wide.__qualname__}"

    # Same qualified name, different fields: the schema itself separates them.
    assert narrow_name == wide_name
    assert make_key({"schema": narrow}) != make_key({"schema": wide})


def test_explicit_inputs_still_overrides_schema_class_keying():
    llm = PromptOnlyLLM(CacheService(MemoryStore()))

    assert llm.generate_structured("hello", Answer) == "Answer"
    # inputs= dropped the schema, so the second call reads the first entry.
    assert llm.generate_structured("hello", Score) == "Answer"
    assert llm.calls == 1


def test_non_pydantic_class_argument_keys_by_qualified_name():
    assert normalize(PlainSchema) == {
        "__hypercache_type__": "type",
        "value": f"{PlainSchema.__module__}.{PlainSchema.__qualname__}",
    }
    assert make_key({"schema": PlainSchema}) != make_key({"schema": Answer})
