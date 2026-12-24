import pytest

from promptantic.form import (
    FormValidationError,
    build_form,
    field_errors,
    plain_text,
    target_for,
)


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        (r"^\p{L}+$", "Zoë", "a1"),  # pydantic's engine has it, re doesn't
        (r"^(?=.*\d)(?=.*[a-z]).+$", "a1", "aa"),  # the other way round
        (r"^(.)\1$", "aa", "ab"),
        ("^(a+)+$", "a" * 40, "a" * 40 + "b"),  # re wouldn't come to an end
    ],
)
def test_patterns_of_both_regex_engines(pattern: str, good: str, bad: str) -> None:
    schema = {"type": "string", "pattern": pattern}
    node, target = build_form(schema), target_for(schema)
    assert field_errors(node, good) == []
    assert target.validate(good) == good
    assert field_errors(node, bad) == [f"Must match {pattern}"]
    with pytest.raises(FormValidationError, match="does not match"):
        target.validate(bad)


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


def test_plain_text_has_no_control_characters() -> None:
    assert plain_text("a\r\nb\tc") == "a\nb\tc"
    assert (
        plain_text("\x1b]52;c;QQ==\x07 \x9b31m\x7f\r")
        == "\ufffd]52;c;QQ==\ufffd \ufffd31m\ufffd\ufffd"
    )
