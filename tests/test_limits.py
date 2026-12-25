"""Short schemas from somebody else that keep the form busy (nearly) without end."""

import asyncio
from typing import TYPE_CHECKING, Any, cast

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
import pytest

from promptantic import FormValidationError, SchemaError, target_for
from promptantic.form import build_form, variant_index
from promptantic.form.values import field_errors
from promptantic.sequential import fill_sequential


if TYPE_CHECKING:
    from promptantic.form import ObjectNode, UnionNode


def _nested(levels: int) -> Any:
    value: Any = 1
    for _ in range(levels):
        value = [value]
    return value


def _field(schema: dict[str, Any], **rest: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"x": schema}, "required": ["x"], **rest}


def _unevaluated(levels: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"properties": {"x": {}}}
    for _ in range(levels):
        schema = {"allOf": [schema], "unevaluatedProperties": False}
    return schema


def _doubled(levels: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"const": 1}
    for _ in range(levels):
        schema = {"type": "object", "properties": {"a": schema, "b": schema}}
        schema["required"] = ["a", "b"]
    return schema


ITEMS_TWICE = _field(
    {"$ref": "#/$defs/a"},
    **{"$defs": {"a": {"allOf": [{"items": {"$ref": "#/$defs/a"}}] * 2}}},
)


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        (ITEMS_TWICE, {"x": _nested(40)}),
        ({**_field({"type": "string"}), "allOf": [_unevaluated(40)]}, {"x": "a"}),
    ],
)
def test_validation_ends(schema: dict[str, Any], value: Any):
    target = target_for(schema)
    with pytest.raises(FormValidationError, match="too complex"):
        target.validate(value)


def test_long_values_are_still_validated():
    items = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    target = target_for(_field({"type": "array", "items": items}))
    value = {"x": [{"a": i} for i in range(5000)]}
    assert target.validate(value) == value
    with pytest.raises(FormValidationError, match="x/5000/a"):
        target.validate({"x": [*value["x"], {}]})


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": {"const": 1}, "minItems": 10**9},
        {"type": "array", "items": {"type": "null"}, "minItems": 10**9},
        _doubled(40),
    ],
)
async def test_values_without_a_question_end(schema: dict[str, Any]):
    with create_pipe_input() as pipe:
        session = PromptSession[str](input=pipe, output=DummyOutput())
        with pytest.raises(SchemaError, match="aren't asked"):
            await asyncio.wait_for(fill_sequential(_field(schema), session=session), 20)


def test_references_by_name_are_limited():
    names = range(1000)
    schema = {
        "$defs": {f"d{i}": {"$anchor": f"a{i}"} for i in names},
        "properties": {f"p{i}": {"$ref": f"#a{i}"} for i in names},
    }
    with pytest.raises(SchemaError, match="references by name"):
        target_for(schema)
    assert target_for({"$defs": {"d": {"$anchor": "a"}}, "properties": {"p": {"$ref": "#a"}}})


def test_recursive_union_with_many_variants():
    variants = [
        {"type": "array", "items": {"$ref": "#/$defs/a"}, "maxItems": i} for i in range(300)
    ]
    schema = _field({"$ref": "#/$defs/a"}, **{"$defs": {"a": {"anyOf": variants}}})
    root = cast("ObjectNode", build_form(schema))
    node = cast("UnionNode", root.properties[0].node)
    assert variant_index(node, _nested(6)) == 1  # the first one that allows an item


def test_numbers_and_patterns_that_cannot_be_checked():
    number = build_form({"type": "number", "multipleOf": 2})
    assert field_errors(number, float("nan")) == []  # left to the final validation
    text = build_form({"type": "string", "format": "regex"})
    assert field_errors(text, "(" * 3000 + ")" * 3000) == ["Not a valid regex"]
    schema = {"anyOf": [{"type": "number", "multipleOf": 2}, {"type": "string"}]}
    assert variant_index(cast("UnionNode", build_form(schema)), float("nan")) == 0


async def test_large_values_in_textual():
    pytest.importorskip("textual")
    from textual.app import App
    from textual.widgets import Input

    from promptantic.textual import FormScreen

    fields = {f"f{i}": {"type": "string"} for i in range(100)}
    schema: dict[str, Any] = {
        "$defs": {"section": {"type": "object", "properties": fields}},
        "type": "object",
        "properties": {f"p{i}": {"$ref": "#/$defs/section"} for i in range(40)}
        | {
            "rows": {"type": "array", "items": {"type": "string"}, "default": ["a"] * 1000},
            "map": {
                "type": "object",
                "additionalProperties": {"type": "integer"},
                "default": {str(i): i for i in range(1000)},
            },
        },
        "required": [f"p{i}" for i in range(40)],
    }
    secret = {"type": "string", "format": "password"}
    schema["properties"]["keys"] = {"type": "array", "items": secret, "default": ["k"] * 1000}
    results: list[Any] = []
    app: App[None] = App()
    async with app.run_test() as pilot:
        screen = FormScreen(schema)
        app.push_screen(screen, results.append)
        await pilot.pause()
        assert len(screen.query(Input)) == 2 * 100 + 3
        masked = [inp.password for inp in screen.query(Input) if "," in inp.value]
        assert masked == [False, False, True]
        screen.action_submit()
        await pilot.pause()
    assert not results  # the closed sections are required
    target = target_for(schema)
    assert target.validate(
        {f"p{i}": {} for i in range(40)} | {"rows": ["a"] * 1000, "map": {"1": 1}}
    )
