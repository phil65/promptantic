"""Schemas from somebody else in the sequential form (Textual: ``tests/textual``)."""

import asyncio
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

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
