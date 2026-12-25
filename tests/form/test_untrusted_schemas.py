import json
from typing import TYPE_CHECKING, Any
import urllib.request

from pydantic import BaseModel, Field
import pytest

from promptantic import PromptanticError
from promptantic.form import (
    FormValidationError,
    SchemaError,
    build_form,
    field_errors,
    plain_text,
    target_for,
)


if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        (r"^\p{L}+$", "Zoë", "a1"),  # pydantic's engine has it, re doesn't
        ("^(a+)+$", "a" * 40, "a" * 40 + "b"),  # re wouldn't come to an end
    ],
)
def test_patterns_are_checked_with_pydantics_engine(pattern: str, good: str, bad: str) -> None:
    schema = {"type": "string", "pattern": pattern}
    node, target = build_form(schema), target_for(schema)
    assert field_errors(node, good) == []
    assert target.validate(good) == good
    assert field_errors(node, bad) == [f"Must match {pattern}"]
    with pytest.raises(FormValidationError, match="does not match"):
        target.validate(bad)


# only re has look-around and backreferences, but doesn't come to an end for some patterns
@pytest.mark.parametrize("pattern", [r"^(?=.*\d).+$", r"^(.)\1$", "^(?=x)(x+)+$"])
def test_pattern_only_re_can_compile(pattern: str) -> None:
    text = "x" * 40 + "y"
    target = target_for({"type": "string", "pattern": pattern})
    assert not target.python_patterns
    assert field_errors(build_form(target.schema), text) == []
    assert target.validate(text) == text


def test_pattern_only_re_can_compile_of_python_type() -> None:
    class Model(BaseModel, regex_engine="python-re"):
        code: str = Field(pattern=r"^(.)\1$")

    target = target_for(Model)
    node = build_form(target.schema).properties[0].node
    errors = field_errors(node, "ab", python_patterns=target.python_patterns)
    assert errors == [r"Must match ^(.)\1$"]
    assert field_errors(node, "aa", python_patterns=target.python_patterns) == []


@pytest.mark.parametrize("pattern", [r"\cA", "(", "a{99999999999}", "(?<n>a)(?<n>b)"])
def test_pattern_that_cannot_be_compiled_is_skipped(pattern: str) -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "pattern": pattern, "minLength": 2}},
        "patternProperties": {pattern: {"type": "integer"}},
        "additionalProperties": False,
        "unevaluatedProperties": False,
    }
    target = target_for(schema)
    assert field_errors(build_form(schema).properties[0].node, "xy") == []
    assert target.validate({"a": "xy", "b": "z"}) == {"a": "xy", "b": "z"}
    with pytest.raises(FormValidationError, match="too short"):
        target.validate({"a": "x"})


def test_pattern_properties() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "patternProperties": {r"^\p{Lu}+$": {"type": "integer"}, "^(x+)+$": True},
        "additionalProperties": False,
    }
    target = target_for(schema)
    value = {"a": "1", "É": 2, "xx": None}
    assert target.validate(value) == value
    with pytest.raises(FormValidationError) as exc:
        target.validate({"É": "2", "x" * 40 + "y": 3})
    assert {issue.path for issue in exc.value.issues} == {(), ("É",)}
    assert "unexpected" in str(exc.value)


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": {"a": {"$ref": "{uri}"}}},
        {"not": {"$ref": "{uri}"}},
        {"if": {"$ref": "{uri}#/a"}, "then": {"required": ["a"]}},
        {"properties": {"a": {"items": {"contains": {"$dynamicRef": "{uri}"}}}}},
        {"$id": "{uri}", "patternProperties": {"a": {"$ref": "other.json"}}},
    ],
)
@pytest.mark.parametrize("scheme", ["file", "http"])
def test_references_are_not_loaded(
    schema: dict[str, Any], scheme: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[object] = []
    monkeypatch.setattr(urllib.request, "urlopen", loaded.append)
    path = tmp_path / "part.json"
    path.write_text("{}")
    uri = path.as_uri() if scheme == "file" else "http://localhost/part.json"
    schema = json.loads(json.dumps({"type": "object", **schema}).replace("{uri}", uri))
    with pytest.raises(SchemaError, match="Can't resolve"):
        target_for(schema)
    assert loaded == []


def test_references_inside_the_schema() -> None:
    schema = {
        "$id": "http://localhost/root.json",
        "type": "object",
        "properties": {
            "pointer": {"$ref": "#/$defs/number"},
            "anchor": {"$ref": "#text"},
            "relative": {"$ref": "part.json"},
            "absolute": {"$ref": "http://localhost/part.json#/properties/x"},
        },
        "$defs": {
            "number": {"type": "integer"},
            "text": {"$anchor": "text", "type": "string"},
            "part": {
                "$id": "part.json",
                "type": "object",
                "properties": {"x": {"type": "boolean"}, "y": {"$ref": "#/properties/x"}},
            },
        },
    }
    target = target_for(schema)
    kinds = [prop.node.kind for prop in build_form(schema).properties]
    assert kinds == ["number", "string", "object", "boolean"]
    value = {"pointer": 1, "anchor": "a", "relative": {"x": True, "y": False}, "absolute": True}
    assert target.validate(value) == value
    with pytest.raises(FormValidationError) as exc:
        target.validate({"pointer": "1", "anchor": 1, "relative": {"y": 0}, "absolute": 1})
    paths = {issue.path for issue in exc.value.issues}
    assert paths == {("pointer",), ("anchor",), ("relative", "y"), ("absolute",)}


@pytest.mark.parametrize(
    "part",
    [
        {"$ref": "#/$defs/missing"},
        {"$ref": "#missing"},
        {"$ref": 1},
        {"$ref": "#/properties/part"},
        {"anyOf": [{"$ref": "#/properties/part"}, {"type": "null"}]},
        {"allOf": [{"$ref": "#/properties/part"}]},
        {"not": {"$ref": "#/properties/part"}},
        {"type": "string", "minLength": "x"},
        {"type": "string", "pattern": ["a"]},
        {"type": "number", "maximum": "1"},
        {"type": "number", "multipleOf": 0},
        {"type": "array", "items": "string"},
        {"type": "object", "properties": ["a"]},
        {"type": "object", "required": 1},
        {"type": "text"},
        {"anyOf": {"type": "string"}},
        {"enum": 1},
        [],
    ],
)
def test_unusable_schema_is_reported(part: object) -> None:
    schema = {"type": "object", "properties": {"part": part}}
    with pytest.raises(SchemaError) as exc:
        target_for(schema)
    assert isinstance(exc.value, PromptanticError)


def test_schema_that_grows_without_end_is_reported() -> None:
    levels = {
        str(i): {"anyOf": [{"$ref": f"#/$defs/{i + 1}"}, {"$ref": f"#/$defs/{i + 1}"}]}
        for i in range(30)
    }
    with pytest.raises(SchemaError, match="too complex"):
        target_for({"$ref": "#/$defs/0", "$defs": {**levels, "30": {"type": "string"}}})
    schema: dict[str, Any] = {}
    for _ in range(5000):
        schema = {"not": schema}
    with pytest.raises(SchemaError, match="too deeply"):
        target_for(schema)


_KEYWORDS = [
    "$anchor",
    "$defs",
    "$dynamicAnchor",
    "$dynamicRef",
    "$id",
    "$ref",
    "$schema",
    "additionalProperties",
    "allOf",
    "anyOf",
    "const",
    "contains",
    "contentMediaType",
    "default",
    "dependentRequired",
    "dependentSchemas",
    "deprecated",
    "description",
    "discriminator",
    "else",
    "enum",
    "enumNames",
    "examples",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "format",
    "if",
    "items",
    "maxContains",
    "maxItems",
    "maxLength",
    "maxProperties",
    "maximum",
    "minContains",
    "minItems",
    "minLength",
    "minProperties",
    "minimum",
    "multipleOf",
    "not",
    "nullable",
    "oneOf",
    "pattern",
    "patternProperties",
    "prefixItems",
    "properties",
    "propertyNames",
    "readOnly",
    "required",
    "then",
    "title",
    "type",
    "unevaluatedItems",
    "unevaluatedProperties",
    "uniqueItems",
    "writeOnly",
    "x-enumNames",
]
_VALUES: list[Any] = [
    None,
    True,
    -1,
    10**400,
    float("nan"),
    "x",
    "(",
    [],
    {},
    [None],
    ["x"],
    [[]],
    {"x": 1},
    {"x": {"type": "string"}},
    {"$ref": "#"},
    [{"$ref": "#"}, {"type": "null"}],
    "#",
]


@pytest.mark.parametrize("keyword", _KEYWORDS)
@pytest.mark.parametrize("kind", ["string", "number", "array", "object", None])
def test_any_value_of_a_keyword(keyword: str, kind: str | None) -> None:
    """Either the schema is refused, or its form works."""
    for keyword_value in _VALUES:
        part = {"type": kind, keyword: keyword_value} if kind else {keyword: keyword_value}
        for schema in (part, {"properties": {"x": part}}):
            try:
                target = target_for(schema)
                node = build_form(target.schema)
            except SchemaError:
                continue
            for value in ("a", 1, 10**400, 0.5, ["a", 1], {"x": "a"}, {"x": ["a"]}, None):
                field_errors(node, value)
                try:
                    target.validate(value)
                except FormValidationError:
                    continue


def test_value_that_cannot_be_checked() -> None:
    schema = {"type": "number", "multipleOf": 0.5}
    assert field_errors(build_form(schema), 10**400) == []
    with pytest.raises(FormValidationError, match=r"can't be checked \(OverflowError\)"):
        target_for(schema).validate(10**400)
    value: list[Any] = []
    for _ in range(5000):
        value = [value]
    with pytest.raises(FormValidationError, match=r"can't be checked \(RecursionError\)"):
        target_for({"items": {"$ref": "#"}}).validate(value)


def test_tuple_as_before_2020_12() -> None:
    target = target_for({"type": "array", "items": [{"type": "integer"}, {"type": "string"}]})
    assert target.validate([1, "a", None]) == [1, "a", None]
    with pytest.raises(FormValidationError) as exc:
        target.validate(["a", "a"])
    assert [issue.path for issue in exc.value.issues] == [(0,)]


def test_plain_text_has_no_control_characters() -> None:
    assert plain_text("a\r\nb\tc") == "a\nb\tc"
    assert (
        plain_text("\x1b]52;c;QQ==\x07 \x9b31m\x7f\r")
        == "\ufffd]52;c;QQ==\ufffd \ufffd31m\ufffd\ufffd"
    )


SECRET = {"type": "string", "writeOnly": True, "minLength": 10}
CONDITIONAL = {
    "type": "object",
    "properties": {"kind": {"type": "string"}, "token": {"type": "string"}},
    "if": {"properties": {"kind": {"const": "token"}}},
    "then": {"properties": {"token": SECRET}},
}


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        (CONDITIONAL, {"kind": "token", "token": "hunter2"}),
        ({**CONDITIONAL, "minProperties": 3}, {"kind": "token", "token": "hunter2"}),
        (
            {"type": "object", "patternProperties": {"^x-": {}, "^key-": SECRET}},
            {"key-a": "hunter2"},
        ),
        (
            {"type": "object", "additionalProperties": {"type": "string", "format": "password"}},
            {"a": ["hunter2"]},
        ),
        ({"items": {"items": SECRET, "maxItems": 1}}, [["hunter2", "hunter2!"]]),
        (
            {"allOf": [{"properties": {"a": SECRET}}, {"properties": {"a": False}}]},
            {"a": "hunter2"},
        ),
    ],
)
def test_messages_do_not_quote_secrets_the_form_does_not_know(schema: Any, value: Any) -> None:
    with pytest.raises(FormValidationError) as error:
        target_for(schema).validate(value)
    assert "hunter2" not in str(error.value)
    assert all(issue.message for issue in error.value.issues)


def test_messages_quote_other_values() -> None:
    schema = {**CONDITIONAL, "additionalProperties": {"type": "integer"}}
    with pytest.raises(FormValidationError) as error:
        target_for(schema).validate({"kind": "token", "token": "hunter2", "size": "big"})
    messages = {issue.path: issue.message for issue in error.value.issues}
    assert messages == {
        ("token",): "The value is too short",
        ("size",): "'big' is not of type 'integer'",
    }
