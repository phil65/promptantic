"""Schemas from somebody else: their texts are only shown, and they can contain themselves."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
import pytest
from textual.widgets import Collapsible, Input, Select, Static, Switch

from promptantic.form import target_for
from promptantic.textual import FormApp, editors
from promptantic.textual.editors import ClosedEditor, ObjectEditor, TextEditor


TEXT = "[/x] [@click=app.quit]list[str][/] \\"


def shown(app: FormApp) -> str:
    """What the screen shows."""
    strips = app.screen._compositor.render_strips()
    return "\n".join(strip.text for strip in strips)


def field(**prop: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"a": prop}}


NESTED = {"type": "object", "properties": {"b": {"type": "string"}}}


@pytest.mark.parametrize(
    "schema",
    [
        {"title": TEXT, **field(type="string")},
        field(title=TEXT, type="string"),
        {"type": "object", "properties": {TEXT.lower(): {"type": "string"}}},
        field(description=TEXT, type="string"),
        field(examples=[TEXT], type="string"),
        field(default=TEXT, type="string"),
        field(format=TEXT, type="string"),
        field(enum=[TEXT, "b"], default=TEXT),
        field(oneOf=[{"const": 1, "title": TEXT}, {"const": 2}], default=1),
        field(enum=[TEXT, None]),
        field(const=TEXT, type=["string", "null"], default=TEXT),
        field(type="array", items={"enum": [TEXT, "b"]}, uniqueItems=True),
        field(anyOf=[{**NESTED, "title": TEXT}, {"type": "integer"}]),
        field(**NESTED, title=TEXT, default={}),
        field(**NESTED, title=TEXT),
        field(anyOf=[NESTED, {"type": "null"}], title=TEXT),
        field(
            type="object", additionalProperties={"type": "null"}, default={"[/x] list[str]": None}
        ),
        field(type="object", additionalProperties={**NESTED, "title": TEXT}, default={"k": {}}),
    ],
)
async def test_schema_text_is_not_parsed_as_markup(schema: dict[str, Any]) -> None:
    app = FormApp(target_for(schema))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        if not app.query(Input) and app.query(Select):  # its options are on the overlay
            app.query(Select).first().expanded = True
            await pilot.pause()
        text = shown(app).lower()
        assert "[/x]" in text
        assert "list[str]" in text


@pytest.mark.parametrize(
    ("prop", "typed", "message"),
    [
        ({"format": "email"}, "[/x]", "'[/x]' is not a 'email'"),
        ({"pattern": "^[/a-z]+$"}, "A", "does not match '^[/a-z]+$'"),
    ],
)
async def test_errors_are_not_parsed_as_markup(
    prop: dict[str, Any], typed: str, message: str
) -> None:
    app = FormApp(target_for(field(type="string", **prop)))
    async with app.run_test(size=(120, 40)) as pilot:
        app.query(Input).first().value = typed
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert message in shown(app)


async def test_summary_is_not_parsed_as_markup() -> None:
    app = FormApp(target_for({**field(type="string"), "not": {"const": {"a": "[/x]"}}}))
    async with app.run_test(size=(120, 40)) as pilot:
        app.query(Input).first().value = "[/x]"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert "should not be valid under {'const': {'a': '[/x]'}}" in shown(app)


async def test_control_characters_do_not_reach_the_terminal() -> None:
    text = "\x1b]0;x\x07"
    schema = {
        "title": text,
        "type": "object",
        "properties": {
            "a": {"type": "string", "title": text, "description": text, "default": text},
            "b": {"type": "string", "examples": [text]},
            "c": {"enum": [text], "type": ["string", "null"], "default": text},
        },
    }
    app = FormApp(target_for(schema))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert "\x1b" not in shown(app)
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"a": text, "c": text}  # only shown differently


async def test_choices_are_still_found_by_typing() -> None:
    app = FormApp(target_for(field(enum=["one", "two[/x]"])))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("t", "w", "enter")
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"a": "two[/x]"}


class Node(BaseModel):
    value: int = 0
    next: Node | None = None


async def test_recursive_model_is_built_when_switched_on() -> None:
    app = FormApp(target_for(Node))
    async with app.run_test(size=(100, 60)) as pilot:
        for count in (1, 2, 3):
            await pilot.pause()
            assert len(app.query(Input)) == count
            app.query(Input).last().value = str(count)
            app.query(Switch).last().value = count < 3  # noqa: PLR2004
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Node(value=1, next=Node(value=2, next=Node(value=3)))


async def test_recursive_model_shows_given_values() -> None:
    app = FormApp(target_for(Node), initial={"value": 1, "next": {"value": 2}})
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        assert [i.value for i in app.query(Input)] == ["1", "2"]
        app.query(Switch).first().value = False  # hides it, and makes the value null
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Node(value=1)


async def test_optional_object_is_left_out_until_switched_on() -> None:
    schema = {
        "type": "object",
        "properties": {"value": {"type": "integer"}, "next": {"$ref": "#"}},
        "required": ["value"],
    }
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        app.query(Input).first().value = "1"
        root = app.query(ObjectEditor).first()
        assert root.get_value() == {"value": 1}
        app.query(Switch).first().value = True
        await pilot.pause()
        app.query(Input).last().value = "2"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"value": 1, "next": {"value": 2}}


class Number(BaseModel):
    kind: Literal["number"] = "number"
    value: int = 0


class Add(BaseModel):
    kind: Literal["add"] = "add"
    left: Add | Number
    right: Add | Number


async def test_required_part_like_its_container_is_built_when_opened() -> None:
    app = FormApp(target_for(Add))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        left, right = app.query(ClosedEditor)
        app.action_submit()  # the parts of the closed sections are missing
        await pilot.pause()
        assert app.is_running
        left.query_one(Collapsible).collapsed = False
        await pilot.pause()
        assert len(left.query(ClosedEditor)) == 2  # noqa: PLR2004
        for select in [*left.query(Select), *app.query(Select)[-1:]]:
            select.value = 1  # number
        await pilot.pause()
        assert not right.is_attached
        app.query(Input).last().value = "5"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    zero = Number()
    assert app.return_value == Add(left=Add(left=zero, right=zero), right=Number(value=5))


@pytest.mark.parametrize(
    "schema",
    [
        field(**{"$ref": "#", "default": {}}),  # every level has a starting value
        {"type": "object", "properties": {"a": {"$ref": "#"}}, "required": ["a"]},
        field(type="array", prefixItems=[{"$ref": "#/properties/a"}] * 2),
        {  # not recursive, but nested too deep to show at once
            "type": "object",
            "properties": {"p0": {"$ref": "#/$defs/d0"}},
            "required": ["p0"],
            "$defs": {
                f"d{i}": {
                    "type": "object",
                    "properties": {f"p{i + 1}": {"$ref": f"#/$defs/d{i + 1}"}},
                    "required": [f"p{i + 1}"],
                }
                for i in range(30)
            }
            | {"d30": {"type": "string"}},
        },
        {  # not recursive, but 2^30 parts
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/d0"}},
            "$defs": {
                f"d{i}": {
                    "type": "object",
                    "properties": {f"{x}{i}": {"$ref": f"#/$defs/d{i + 1}"} for x in "xy"},
                    "required": [f"x{i}", f"y{i}"],
                }
                for i in range(30)
            }
            | {"d30": {"type": "string"}},
            "required": ["a"],
        },
    ],
)
async def test_schemas_without_end_are_shown(
    schema: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(editors, "_OPEN_SECTIONS", 10)  # faster
    app = FormApp(target_for(schema))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.query(ClosedEditor)
        app.action_submit()
        await pilot.pause()
        app.action_cancel()
        await pilot.pause()
    assert app.cancelled


async def test_closed_sections_keep_their_starting_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editors, "_OPEN_SECTIONS", 10)  # faster

    class Point(BaseModel):
        x: int

    class Path(BaseModel):
        points: list[Point]

    value = {"points": [{"x": i} for i in range(12)]}
    app = FormApp(target_for(Path), initial=value)
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        closed = app.query(ClosedEditor)
        assert len(closed) == 2  # noqa: PLR2004
        closed.last().query_one(Collapsible).collapsed = False
        await pilot.pause()
        app.query(Input).last().value = "-1"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert [p.x for p in app.return_value.points] == [*range(11), -1]


async def test_errors_show_at_the_field_of_an_opened_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(editors, "_OPEN_SECTIONS", 1)

    class Point(BaseModel):
        x: int

        @field_validator("x")
        @classmethod
        def is_small(cls, x: int) -> int:
            if x > 9:  # noqa: PLR2004
                msg = "too large"
                raise ValueError(msg)
            return x

    class Path(BaseModel):
        points: list[Point]

    app = FormApp(target_for(Path), initial={"points": [{"x": 1}, {"x": 2}]})
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        section = app.query(ClosedEditor).last()
        section.query_one(Collapsible).collapsed = False
        await pilot.pause()
        app.query(Input).last().value = "10"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        errors = [e for e in app.query(".pa-errors") if not e.has_class("-empty")]
        assert [str(error.render()) for error in errors] == ["Value error, too large"]
        assert errors[0].parent is app.query(TextEditor).last()


async def test_pattern_re_cannot_compile() -> None:
    app = FormApp(target_for(field(type="string", pattern=r"^\p{L}+$")))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        assert r"Must match ^\p{L}+$" in shown(app)
        await pilot.press("backspace", "Z")
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"a": "Z"}


async def test_pattern_only_re_can_compile_of_python_type() -> None:
    class Inner(BaseModel, regex_engine="python-re"):
        code: str = Field(pattern=r"^(.)\1$")

    class Model(BaseModel):
        inner: Inner

    app = FormApp(target_for(Model))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one(Input).value = "ab"
        await pilot.pause()
        assert r"Must match ^(.)\1$" in shown(app)


async def test_labels_and_starting_values_of_other_types() -> None:
    schema = {
        "title": ["T"],
        "type": "object",
        "properties": {
            "a": {"type": "string", "title": 1, "description": {"x": 1}, "examples": 1},
            "b": {"oneOf": [{"const": 1, "title": ["one"]}, {"const": 2, "title": None}]},
            "c": {"type": "number", "multipleOf": 0.5, "maximum": 10**400, "default": 10**400 + 1},
            "d": {"type": "object", "required": ["x"], "default": 1},
            "e": {"items": [{"type": "string"}], "default": "x"},
        },
    }
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        app.query(Input).first().value = "x"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert "{'x': 1}" in shown(app)
        assert "finite number" in str(app.query_one("#pa-summary", Static).content)
