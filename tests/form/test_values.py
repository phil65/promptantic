import datetime as dt
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt
import pytest

from promptantic.form import (
    UNSET,
    AnyNode,
    ArrayNode,
    FieldError,
    FormValidationError,
    Meta,
    NumberNode,
    ObjectNode,
    StringNode,
    UnionNode,
    build_form,
    field_errors,
    parse_text,
    target_for,
    variant_index,
)


def test_parse_text() -> None:
    integer = NumberNode(meta=Meta(), integer=True)
    number = NumberNode(meta=Meta())
    parsed = [parse_text(integer, " 1_000 "), parse_text(number, "2.5"), parse_text(number, "3")]
    assert parsed == [1000, 2.5, 3]
    assert parse_text(StringNode(meta=Meta()), "") is UNSET
    assert parse_text(AnyNode(meta=Meta()), '{"a": [1]}') == {"a": [1]}
    with pytest.raises(FieldError, match="whole number"):
        parse_text(integer, "1.5")
    with pytest.raises(FieldError, match="JSON"):
        parse_text(AnyNode(meta=Meta()), "{nope")


@pytest.mark.parametrize(
    ("node", "value", "expected"),
    [
        (StringNode(meta=Meta(), min_length=2), "a", ["At least 2 character(s)"]),
        (StringNode(meta=Meta(), pattern=r"^\d+$"), "12a", [r"Must match ^\d+$"]),
        (StringNode(meta=Meta(), format="email"), "nope", ["Not a valid email"]),
        (StringNode(meta=Meta(), format="email"), "a@b.de", []),
        # pydantic would take it for a Unix timestamp
        (StringNode(meta=Meta(), format="date-time"), "20261126", ["Not a valid date-time"]),
        (NumberNode(meta=Meta(), minimum=0, maximum=10), 11, ["At most 10"]),
        (NumberNode(meta=Meta(), exclusive_minimum=0), 0, ["More than 0"]),
        (NumberNode(meta=Meta(), multiple_of=0.1), 0.3, []),
        (NumberNode(meta=Meta(), integer=True), 1.5, ["Must be a whole number"]),
        (StringNode(meta=Meta()), None, ["A value is required"]),
        (StringNode(meta=Meta(), nullable=True), None, []),
    ],
)
def test_field_errors(node, value, expected: list[str]) -> None:
    assert field_errors(node, value) == expected


def test_booleans_are_no_numbers_in_choices() -> None:
    node = build_form({"enum": [0, 1, [1], {"a": 1}]})
    assert [field_errors(node, value) for value in (1, 1.0, [1], {"a": 1})] == [[]] * 4
    for value in (True, [True], {"a": True}, [1, 1]):
        assert field_errors(node, value) == ["Pick one of the options"]


def test_collection_field_errors() -> None:
    schema = {"type": "array", "items": {"type": "integer"}, "minItems": 1, "uniqueItems": True}
    node = build_form(schema)
    assert isinstance(node, ArrayNode)
    assert field_errors(node, []) == ["At least 1 item(s)"]
    assert field_errors(node, [1, 1]) == ["Items must be unique"]
    obj = build_form({"properties": {"a": {"type": "string", "title": "A"}}, "required": ["a"]})
    assert isinstance(obj, ObjectNode)
    assert field_errors(obj, {}) == ["A is required"]


def test_json_schema_target_reports_every_issue() -> None:
    target = target_for({
        "type": "object",
        "properties": {"age": {"type": "integer", "minimum": 0}, "mail": {"format": "email"}},
        "required": ["age"],
    })
    assert target.validate({"age": 3}) == {"age": 3}
    with pytest.raises(FormValidationError) as info:
        target.validate({"age": -1, "mail": "nope"})
    assert {issue.path for issue in info.value.issues} == {("age",), ("mail",)}


class Item(BaseModel):
    name: str = Field(min_length=1)
    qty: int = 1


def test_type_target_returns_instances() -> None:
    target = target_for(Item)
    assert target.title == "Item"
    item = target.validate({"name": "pen"})
    assert item == Item(name="pen")
    with pytest.raises(FormValidationError) as info:
        target.validate({"name": "", "qty": "x"})
    assert {issue.path for issue in info.value.issues} == {("name",), ("qty",)}


def test_other_python_types() -> None:
    from dataclasses import dataclass

    @dataclass
    class Point:
        x: int
        y: int = 0

    target = target_for(Point)
    assert target.validate({"x": 1}) == Point(1, 0)
    assert target_for(list[int]).validate([1, 2]) == [1, 2]


def test_missing_required_properties_are_placed_at_the_property() -> None:
    target = target_for({
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "string"}, "c": {}},
        "required": ["a", "b"],
    })
    with pytest.raises(FormValidationError) as info:
        target.validate({"c": 1})
    assert [(issue.path, issue.message) for issue in info.value.issues] == [
        (("a",), "Field required"),
        (("b",), "Field required"),
    ]


@pytest.mark.parametrize(
    ("fmt", "good", "bad"),
    [
        ("date-time", ["2026-11-26T10:00:00", "2026-11-26T10:00:00Z", "2026-11-26 10:00"], ["x"]),
        ("time", ["10:00", "10:00:00", "10:00:00+01:00"], ["noon", "25:00"]),
        ("uri", ["https://example.org/a?b=1", "mailto:a@b.de"], ["example.org", "http://a b"]),
    ],
)
def test_format_checks_dont_depend_on_jsonschema_extras(
    fmt: str, good: list[str], bad: list[str]
) -> None:
    # without jsonschema's format extras any text passed as date-time / uri; with them
    # a date-time without UTC offset (what pydantic accepts) was rejected while typing
    node = StringNode(meta=Meta(), format=fmt)
    assert [field_errors(node, value) for value in good] == [[]] * len(good)
    assert [field_errors(node, value) for value in bad] == [[f"Not a valid {fmt}"]] * len(bad)


class Size(Enum):
    S = "s"


class Strict(BaseModel):
    model_config = ConfigDict(strict=True)

    day: dt.date
    size: Size
    pair: tuple[int, str]
    tags: set[str]
    at: Annotated[dt.datetime, Field(strict=True)]


def test_strict_model_accepts_the_values_of_the_form() -> None:
    value = {"day": "2026-11-26", "size": "s", "pair": [1, "a"], "tags": ["x"]}
    at = dt.datetime(2026, 11, 26, 10, 0)
    assert target_for(Strict).validate({**value, "at": "2026-11-26T10:00:00"}) == Strict(
        day=dt.date(2026, 11, 26), size=Size.S, pair=(1, "a"), tags={"x"}, at=at
    )
    with pytest.raises(FormValidationError):
        target_for(Strict).validate({**value, "at": "noon"})


def test_validation_from_json_changes_nothing_else() -> None:
    class Mixed(BaseModel):
        number: Annotated[int, Field(strict=True)] = 1
        either: dt.date | str = ""
        first: Annotated[StrictInt | str, Field(union_mode="left_to_right")] = 1

    # as pydantic takes the values itself: text stays text in a union, numbers are no text
    assert target_for(Mixed).validate({"either": "2026-11-26"}).either == "2026-11-26"
    assert target_for(Mixed).validate({"first": "5"}).first == "5"
    with pytest.raises(FormValidationError, match="number: Input should be a valid integer"):
        target_for(Mixed).validate({"number": "5"})


@pytest.mark.parametrize("text", ["20261126", "-5", "+5", "5.5", "5.", ".5", "0"])
@pytest.mark.parametrize("fmt", ["date", "date-time"])
def test_a_number_is_no_date(fmt: str, text: str) -> None:
    with pytest.raises(FieldError, match=f"Not a valid {fmt}"):
        parse_text(StringNode(meta=Meta(), format=fmt), text)


def test_schema_target_checks_date_time_and_uri() -> None:
    target = target_for({
        "type": "object",
        "properties": {"at": {"format": "date-time"}, "link": {"format": "uri"}},
    })
    with pytest.raises(FormValidationError) as exc_info:
        target.validate({"at": "garbage", "link": "no scheme"})
    assert {issue.path for issue in exc_info.value.issues} == {("at",), ("link",)}
    assert target.validate({"at": "2026-11-26T10:00:00Z", "link": "https://a.de"})


def test_schema_target_accepts_null_for_openapi_nullable() -> None:
    schema = {
        "$defs": {"Note": {"type": "string", "minLength": 2}},
        "type": "object",
        "required": ["note", "kind", "ref_note"],
        "properties": {
            "note": {"type": "string", "minLength": 2, "nullable": True},
            "kind": {"enum": ["a", "b"], "nullable": True},
            "ref_note": {"$ref": "#/$defs/Note", "nullable": True},
            "opt": {"type": "integer", "nullable": True},
        },
    }
    target = target_for(schema)
    nulls = {"note": None, "kind": None, "ref_note": None, "opt": None}
    assert target.validate(nulls) == nulls
    # non-null invalid values and missing required keys still fail as usual
    with pytest.raises(FormValidationError) as exc_info:
        target.validate({"note": "x", "kind": "c"})
    assert {issue.path for issue in exc_info.value.issues} == {("note",), ("kind",), ("ref_note",)}


def test_variant_index() -> None:
    class Cat(BaseModel):
        kind: Literal["cat"] = "cat"

    class Dog(BaseModel):
        kind: Literal["dog"] = "dog"

    class Holder(BaseModel):
        a: str | int
        b: float | None
        c: Annotated[Cat | Dog, Field(discriminator="kind")]
        d: list[int] | dict[str, int] | bool

    form = build_form(target_for(Holder).schema)
    assert isinstance(form, ObjectNode)
    a, b, c, d = (p.node for p in form.properties)
    assert isinstance(a, UnionNode)
    assert isinstance(b, NumberNode)  # "X or None" is a nullable X, not a union
    assert isinstance(c, UnionNode)
    assert isinstance(d, UnionNode)
    assert [variant_index(a, v) for v in ("x", 5, UNSET, 1.5)] == [0, 1, 0, 0]
    assert [variant_index(c, {"kind": "dog"}), variant_index(c, {})] == [1, 0]
    assert [variant_index(d, v) for v in ([1], {"k": 1}, True)] == [0, 1, 2]


def test_variant_index_looks_into_the_value() -> None:
    class A(BaseModel):
        a: int = 0

    class B(BaseModel):
        b: int = 0
        c: str

    class Open(BaseModel, extra="allow"):
        a: int = 0

    class Holder(BaseModel):
        models: A | B
        lists: list[int] | list[str]
        nested: list[A] | list[B]
        extra: Open | B
        tuples: tuple[int] | tuple[int, str] | tuple[int, int]
        maps: A | dict[str, int] | dict[str, str]

    form = build_form(target_for(Holder).schema)
    assert isinstance(form, ObjectNode)
    nodes = {prop.name: prop.node for prop in form.properties}

    def index(name: str, value: object) -> int | None:
        node = nodes[name]
        assert isinstance(node, UnionNode)
        return variant_index(node, value)

    # also a value that isn't complete (no "c") belongs to the model with its keys
    assert [index("models", v) for v in ({}, {"a": 1}, {"b": 7}, {"b": 7, "c": ""})] == [0, 0, 1, 1]
    assert [index("lists", v) for v in ([], [1], ["a"])] == [0, 0, 1]
    assert [index("nested", v) for v in ([{}], [{"b": 1}], [{"a": 1}, {}])] == [0, 1, 0]
    assert [index("extra", v) for v in ({"b": 1, "c": ""}, {"z": 1})] == [1, 0]
    assert [index("tuples", v) for v in ([1], [1, "a"], [1, 2])] == [0, 1, 2]
    assert [index("maps", v) for v in ({"a": 1}, {"k": 1}, {"k": "v"})] == [0, 1, 2]


def test_variant_index_of_a_deep_value_in_a_recursive_union() -> None:
    node = {"type": "object", "properties": {"next": {"$ref": "#"}}}
    other = {**node, "properties": {**node["properties"], "x": {"type": "integer"}}}
    form = build_form({"anyOf": [node, other]})
    assert isinstance(form, UnionNode)
    value: dict[str, object] = {}
    for _ in range(50):
        value = {"next": value}
    assert variant_index(form, value) == 0  # without comparing all 2^50 combinations
    assert variant_index(form, {"next": {"x": 1}}) == 0
    assert variant_index(form, {"x": 1, "next": value}) == 1


def test_decimals_are_checked_while_typing() -> None:
    class Price(BaseModel):
        amount: Annotated[
            Decimal, Field(ge=1, lt=10, multiple_of=Decimal("0.05"), decimal_places=2)
        ]

    node = build_form(target_for(Price).schema)
    assert isinstance(node, ObjectNode)
    amount = node.properties[0].node
    assert isinstance(amount, StringNode)
    assert parse_text(amount, " 1_0.50 ") == "10.50"
    assert field_errors(amount, "1.10") == []
    assert field_errors(amount, "0.95") == ["At least 1"]
    assert field_errors(amount, "10") == ["Less than 10"]
    assert field_errors(amount, "1.11") == ["A multiple of 0.05"]
    assert field_errors(amount, "1.105") == ["Too many digits"]
    assert field_errors(amount, "inf") == ["Enter a finite number"]
    assert field_errors(amount, "abc") == ["Enter a number"]
    # another schema may use these keys, too
    other = {"type": "string", "pattern": "(", "x-decimal": True}
    for limits in ("no", {"ge": "no", "le": "nan", "gt": None, "multiple_of": 0}):
        node = build_form({**other, "x-decimal-limits": limits})
        assert field_errors(node, "5") == []
