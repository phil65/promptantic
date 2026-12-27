from datetime import date
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr
import pytest

from promptantic.form import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    ChoiceNode,
    Meta,
    NullNode,
    NumberNode,
    ObjectNode,
    SchemaError,
    StringNode,
    TupleNode,
    UnionNode,
    build_form,
    key_error,
    target_for,
)


def form_of(model: type) -> ObjectNode:
    node = build_form(target_for(model).schema)
    assert isinstance(node, ObjectNode)
    return node


def prop(node: ObjectNode, name: str):
    return next(p for p in node.properties if p.name == name)


class Color(Enum):
    RED = "red"
    GREEN = "green"


class Address(BaseModel):
    street: str
    city: str = "Berlin"


class Cat(BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int = 9


class Dog(BaseModel):
    kind: Literal["dog"] = "dog"
    good: bool = True


class Person(BaseModel):
    """A person."""

    name: Annotated[str, Field(min_length=1, max_length=40, description="Full name")]
    age: Annotated[int, Field(ge=0, lt=150)]
    email: str | None = None
    born: date | None = None
    color: Color = Color.RED
    mood: Literal["happy", "sad"] = "happy"
    tags: list[str] = []
    picks: set[Color] = set()
    address: Address
    previous: list[Address] = []
    scores: dict[str, int] = {}
    point: tuple[int, int] = (0, 0)
    pet: Annotated[Cat | Dog, Field(discriminator="kind")]
    password: SecretStr = SecretStr("x")


def test_pydantic_model_fields() -> None:
    form = form_of(Person)
    assert form.meta.title == "Person"
    assert form.meta.description == "A person."

    name = prop(form, "name")
    assert name.required
    assert isinstance(name.node, StringNode)
    assert (name.node.min_length, name.node.max_length) == (1, 40)
    assert name.node.meta.description == "Full name"

    age = prop(form, "age").node
    assert isinstance(age, NumberNode)
    assert age.integer
    assert (age.minimum, age.exclusive_maximum) == (0, 150)

    email = prop(form, "email")
    assert not email.required
    assert isinstance(email.node, StringNode)
    assert email.node.nullable
    assert email.node.meta.default is None

    born = prop(form, "born").node
    assert isinstance(born, StringNode)
    assert born.format == "date"
    assert born.nullable


def test_choices_from_enums_and_literals() -> None:
    form = form_of(Person)
    color = prop(form, "color").node
    assert isinstance(color, ChoiceNode)
    assert [c.value for c in color.choices] == ["red", "green"]
    assert color.meta.default == "red"
    mood = prop(form, "mood").node
    assert isinstance(mood, ChoiceNode)
    assert [c.label for c in mood.choices] == ["happy", "sad"]


def test_collections() -> None:
    form = form_of(Person)
    tags = prop(form, "tags").node
    assert isinstance(tags, ArrayNode)
    assert isinstance(tags.items, StringNode)
    assert not tags.multi_choice

    picks = prop(form, "picks").node
    assert isinstance(picks, ArrayNode)
    assert picks.unique
    assert picks.multi_choice

    scores = prop(form, "scores").node
    assert isinstance(scores, ObjectNode)
    assert scores.is_map
    assert isinstance(scores.additional, NumberNode)

    point = prop(form, "point").node
    assert isinstance(point, TupleNode)
    assert [type(p) for p in point.positions] == [NumberNode, NumberNode]


def test_nested_models_resolve_refs() -> None:
    form = form_of(Person)
    address = prop(form, "address").node
    assert isinstance(address, ObjectNode)
    assert [p.name for p in address.properties] == ["street", "city"]
    assert prop(address, "city").node.meta.default == "Berlin"
    previous = prop(form, "previous").node
    assert isinstance(previous, ArrayNode)
    assert isinstance(previous.items, ObjectNode)


def test_discriminated_union() -> None:
    pet = prop(form_of(Person), "pet").node
    assert isinstance(pet, UnionNode)
    assert pet.discriminator == "kind"
    assert [v.label for v in pet.variants] == ["cat", "dog"]
    cat = pet.variants[0].node
    assert isinstance(cat, ObjectNode)
    assert [p.name for p in cat.properties] == ["kind", "lives"]


def test_secret() -> None:
    password = prop(form_of(Person), "password").node
    assert isinstance(password, StringNode)
    assert password.secret


class Tree(BaseModel):
    value: int
    children: list[Tree] = []


def test_recursive_model_builds_lazily() -> None:
    form = form_of(Tree)
    children = prop(form, "children").node
    assert isinstance(children, ArrayNode)
    child = children.items
    assert isinstance(child, ObjectNode)
    grandchildren = prop(child, "children").node
    assert isinstance(grandchildren, ArrayNode)
    assert isinstance(grandchildren.items, ObjectNode)


def test_json_schema_2020_12_features() -> None:
    schema = {
        "$id": "https://example.com/thing.json",
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string", "format": "uuid"},
            "size": {"type": ["integer", "string"]},
            "maybe": {"type": ["boolean", "null"]},
            "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"$ref": "#count"}]},
            "level": {"oneOf": [{"const": 1, "title": "Low"}, {"const": 2, "title": "High"}]},
            "nothing": {"type": "null"},
            "free": {},
            "labelled": {"enum": ["a", "b"], "x-enumNames": ["Option A", "Option B"]},
            "legacy": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
            "extras": {"x-completions": ["one", "two"], "type": "string"},
        },
        "$defs": {"count": {"$anchor": "count", "type": "integer", "minimum": 0}},
    }
    form = build_form(schema)
    assert isinstance(form, ObjectNode)
    assert prop(form, "id").required
    size = prop(form, "size").node
    assert isinstance(size, UnionNode)
    assert [v.label for v in size.variants] == ["integer", "string"]
    maybe = prop(form, "maybe").node
    assert isinstance(maybe, BooleanNode)
    assert maybe.nullable
    pair = prop(form, "pair").node
    assert isinstance(pair, TupleNode)
    count = pair.positions[1]
    assert isinstance(count, NumberNode)
    assert count.integer
    level = prop(form, "level").node
    assert isinstance(level, ChoiceNode)
    assert [(c.value, c.label) for c in level.choices] == [(1, "Low"), (2, "High")]
    assert isinstance(prop(form, "nothing").node, NullNode)
    assert isinstance(prop(form, "free").node, AnyNode)
    labelled = prop(form, "labelled").node
    assert isinstance(labelled, ChoiceNode)
    assert [c.label for c in labelled.choices] == ["Option A", "Option B"]
    legacy = prop(form, "legacy").node
    assert isinstance(legacy, NumberNode)
    assert legacy.exclusive_minimum == 0
    assert prop(form, "extras").node.meta.extensions == {"completions": ["one", "two"]}


def test_all_of_and_openapi_nullable() -> None:
    schema = {
        "allOf": [
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            {"properties": {"b": {"type": "integer", "nullable": True}}},
        ]
    }
    form = build_form(schema)
    assert isinstance(form, ObjectNode)
    assert [(p.name, p.required) for p in form.properties] == [("a", True), ("b", False)]
    assert form.properties[1].node.nullable


def test_mcp_elicitation_schema() -> None:
    """MCP elicitation: a flat object of primitives, the restricted subset."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "title": "Your name", "minLength": 1},
            "count": {"type": "integer", "minimum": 1, "default": 3},
            "agree": {"type": "boolean"},
            "size": {"type": "string", "enum": ["s", "m"], "enumNames": ["Small", "Medium"]},
            "tags": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}},
        },
        "required": ["name"],
    }
    form = build_form(schema)
    assert isinstance(form, ObjectNode)
    assert [p.label for p in form.properties] == ["Your name", "Count", "Agree", "Size", "Tags"]
    assert [prop(form, "count").node.meta.default] == [3]
    assert prop(form, "name").node.meta.default is UNSET
    tags = prop(form, "tags").node
    assert isinstance(tags, ArrayNode)
    assert tags.multi_choice


def test_unresolvable_ref() -> None:
    with pytest.raises(SchemaError, match="missing"):
        build_form({"$ref": "#/$defs/missing"})
    # nested parts are built while the form is shown: they can still be entered as JSON
    form = build_form({"properties": {"x": {"$ref": "#/$defs/missing", "title": "X"}}})
    assert isinstance(form, ObjectNode)
    assert isinstance(prop(form, "x").node, AnyNode)
    assert prop(form, "x").node.meta.title == "X"


def test_union_labels_and_inferred_discriminator() -> None:
    schema = {
        "$defs": {
            "Cat": {"type": "object", "properties": {"kind": {"const": "cat"}}},
            "Dog": {"type": "object", "properties": {"kind": {"enum": ["dog"]}}},
            "Fish": {"type": "object", "properties": {"fins": {"type": "integer"}}},
        },
        "type": "object",
        "properties": {
            # no declared discriminator: "kind" is a const in every variant
            "pet": {"oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}]},
            # OpenAPI mapping: the tag for a $ref; else the $ref's name
            "other": {
                "oneOf": [{"$ref": "#/$defs/Fish"}, {"$ref": "#/$defs/Cat"}],
                "discriminator": {"propertyName": "type", "mapping": {"fish": "#/$defs/Fish"}},
            },
            "value": {
                "anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "string"}]
            },
        },
    }
    form = build_form(schema)
    assert isinstance(form, ObjectNode)
    pet = prop(form, "pet").node
    assert isinstance(pet, UnionNode)
    assert pet.discriminator == "kind"
    assert [v.label for v in pet.variants] == ["cat", "dog"]
    other = prop(form, "other").node
    assert isinstance(other, UnionNode)
    assert other.discriminator == "type"
    assert [v.label for v in other.variants] == ["fish", "Cat"]
    value = prop(form, "value").node
    assert isinstance(value, UnionNode)
    assert [v.label for v in value.variants] == ["list of integer", "string"]


def test_type_list_is_a_union_sharing_the_constraints() -> None:
    node = build_form({"type": ["string", "integer", "null"], "minimum": 1, "maxLength": 3})
    assert isinstance(node, UnionNode)
    assert node.nullable
    string, integer = (v.node for v in node.variants)
    assert isinstance(string, StringNode)
    assert string.max_length == 3  # noqa: PLR2004
    assert isinstance(integer, NumberNode)
    assert integer.integer
    assert integer.minimum == 1


def test_variants_of_one_type_have_their_format_as_label() -> None:
    texts = [{"type": "string", "format": "date"}, {"type": "string", "format": "uuid"}]
    node = build_form({"anyOf": [*texts, {"type": "string"}]})
    assert isinstance(node, UnionNode)
    labels = [variant.label for variant in node.variants]
    assert labels == ["string (date)", "string (uuid)", "string"]


def test_prefix_items_with_items_builds_tuple_with_rest() -> None:
    schema = {
        "type": "array",
        "prefixItems": [{"type": "string"}],
        "items": {"type": "integer"},
        "minItems": 3,
    }
    node = build_form(schema)
    assert isinstance(node, TupleNode)
    assert len(node.positions) == 1
    assert isinstance(node.rest, NumberNode)
    assert node.rest.integer
    assert node.min_items == 3  # noqa: PLR2004
    assert node.allow_extra

    closed = build_form({"type": "array", "prefixItems": [{"type": "string"}], "items": False})
    assert isinstance(closed, TupleNode)
    assert closed.rest is None
    assert not closed.allow_extra

    open_tuple = build_form({"type": "array", "prefixItems": [{"type": "string"}]})
    assert isinstance(open_tuple, TupleNode)
    assert open_tuple.rest is None
    assert open_tuple.allow_extra


def test_pattern_properties() -> None:
    text, number = {"type": "string"}, {"type": "integer"}

    def build(**keywords: object) -> ObjectNode:
        node = build_form({"type": "object", **keywords})
        assert isinstance(node, ObjectNode)
        return node

    closed = build(patternProperties={"^S_": text}, additionalProperties=False)
    assert closed.is_map
    assert isinstance(closed.additional, StringNode)
    assert key_error(closed, "S_a") is None
    assert key_error(closed, "a") == "The key must match ^S_"
    assert closed.value_node("a") is None
    # without additionalProperties, other keys can have anything: so can one not known yet
    others = build(patternProperties={"^S_": text})
    assert isinstance(others.value_node("a"), AnyNode)
    assert isinstance(others.additional, AnyNode)
    patterns = {"^S_": text, "^T_": text, "^I_": number}
    several = build(patternProperties=patterns, additionalProperties=False)
    assert isinstance(several.additional, UnionNode)
    assert [variant.label for variant in several.additional.variants] == ["string", "integer"]
    anything = build(patternProperties={"^S_": {}}, additionalProperties=False)
    assert isinstance(anything.additional, AnyNode)
    nothing = build(patternProperties={"^S_": False}, additionalProperties=False)
    assert nothing.additional is None
    assert key_error(nothing, "S_a") == "This key isn't allowed"


def test_the_key_says_what_its_value_can_be() -> None:
    patterns = {
        "^S_": {"type": "string"},
        "long$": {"minLength": 5},
        "^S_no": False,
        r"^(?!a)b": {"type": "boolean"},  # not checked: look-around
    }
    node = build_form({"patternProperties": patterns, "additionalProperties": {"type": "integer"}})
    assert isinstance(node, ObjectNode)
    kinds = {key: node.value_node(key) for key in ("S_a", "S_long", "S_no", "b")}
    assert kinds["S_a"] == StringNode(meta=Meta())
    assert kinds["S_long"] == StringNode(meta=Meta(), min_length=5)  # both patterns
    assert kinds["S_no"] is None
    assert isinstance(kinds["b"], BooleanNode)
    assert isinstance(node.additional, UnionNode)  # the key isn't known yet
    assert len(node.additional.variants) == 4  # noqa: PLR2004

    class Limits(BaseModel):
        limits: dict[Annotated[str, Field(pattern="^a")], int]

    [prop] = form_of(Limits).properties
    assert isinstance(prop.node, ObjectNode)
    assert isinstance(prop.node.additional, NumberNode)
    assert key_error(prop.node, "b") == "The key must match ^a"


def test_nullable_fields_keep_their_extensions() -> None:
    class Names(BaseModel):
        plain: str = Field("", json_schema_extra={"x-completions": ["a", "b"]})
        nullable: str | None = Field(None, json_schema_extra={"x-completions": ["a", "b"]})
        union: str | int | None = Field(None, json_schema_extra={"x-completions": ["a", "b"]})

    for prop in form_of(Names).properties:
        assert prop.node.meta.extensions["completions"] == ["a", "b"]
    inner = {"type": "string", "x-path": True, "x-order": 1}
    node = build_form({"anyOf": [inner, {"type": "null"}], "x-order": 2})
    assert node.meta.extensions == {"path": True, "order": 2}
