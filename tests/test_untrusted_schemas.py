"""Schemas from somebody else in the sequential form (Textual: ``tests/textual``)."""

import asyncio
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import BaseModel, Field
import pytest

from promptantic.form import FormValidationError, SchemaError
from promptantic.sequential import fill_sequential


async def run(target: Any, keys: str) -> tuple[Any, list[str]]:
    lines: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        result = await asyncio.wait_for(
            fill_sequential(target, session=session, echo=lines.append), timeout=10
        )
    return result, lines


async def test_escape_sequences_are_not_printed() -> None:
    schema = {
        "title": "T\x1b[2J",
        "type": "object",
        "properties": {
            "a": {"type": "string", "description": "D\x1b]0;x\x07"},
            "b": {"enum": ["1\x1b[A", "2"]},
        },
    }
    _, lines = await run(schema, "x\n1\n")
    assert "T\ufffd[2J" in lines
    assert "\x1b" not in "".join(lines)


async def test_optional_object_containing_itself_is_asked_for_first() -> None:
    schema = {
        "type": "object",
        "properties": {"value": {"type": "integer"}, "next": {"$ref": "#"}},
        "required": ["value"],
    }
    result, _ = await run(schema, "1\ny\n2\nn\n")
    assert result == {"value": 1, "next": {"value": 2}}


async def test_pattern_only_re_can_compile_of_python_type() -> None:
    class Model(BaseModel, regex_engine="python-re"):
        code: str = Field(pattern=r"^(.)\1$")

    result, lines = await run(Model, "ab\n\b\baa\n")
    assert "Please fix:" not in lines  # refused at the field already
    assert result == Model(code="aa")


async def test_form_without_fields_that_is_not_valid() -> None:
    schema = {"properties": {"a": {"const": 1}}, "not": {"required": ["a"]}}
    with pytest.raises(FormValidationError):
        await run(schema, "")


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "prefixItems": [{"$ref": "#"}]},
        {"properties": {"next": {"$ref": "#"}}, "required": ["next"]},
    ],
)
async def test_form_without_end(schema: dict[str, Any]) -> None:
    with pytest.raises(SchemaError):
        await run(schema, "")


async def test_choice_label_of_another_type() -> None:
    schema = {
        "properties": {"a": {"oneOf": [{"const": 1, "title": ["one"]}, {"const": 2, "title": 2}]}},
        "required": ["a"],
    }
    result, lines = await run(schema, "['one']\n")
    assert result == {"a": 1}
    assert any("['one']" in line for line in lines)


async def test_text_cut_in_a_secret_prompt_cannot_be_pasted_later() -> None:
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string"},
            "token": {"type": "string", "format": "password"},
            "note": {"type": "string"},
        },
    }
    # ctrl+u cuts, ctrl+y pastes: what was cut at "a" is still there at "note"
    result, _ = await run(schema, "public\x15a\nhunter2\x15other\n\x19\n")
    assert result == {"a": "a", "token": "other", "note": "public"}
