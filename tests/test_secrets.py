"""Secrets that were entered don't show up in later prompts or in messages."""

import asyncio
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import BaseModel, SecretStr
import pytest

from promptantic.form import FormValidationError, target_for
from promptantic.sequential import fill_sequential


class Login(BaseModel):
    user: str
    password: SecretStr
    note: str = ""


async def test_secret_is_not_in_the_history() -> None:
    history = InMemoryHistory()
    with create_pipe_input() as pipe:
        pipe.send_text("ada\nhunter2\nx\n")
        session: PromptSession[str] = PromptSession(
            input=pipe, output=DummyOutput(), history=history
        )
        form = fill_sequential(Login, session=session, echo=lambda _: None)
        result = await asyncio.wait_for(form, timeout=10)
    assert result == Login(user="ada", password=SecretStr("hunter2"), note="x")
    assert history.get_strings() == ["ada", "x"]


PASSWORD = {"type": "string", "format": "password", "minLength": 12}


@pytest.mark.parametrize(
    ("schema", "value", "message"),
    [
        (PASSWORD, "hunter2", "The value is too short"),
        (
            {"type": "string", "writeOnly": True, "pattern": "^x"},
            "hunter2",
            r"does not match '\^x'",
        ),
        ({"$ref": "#/$defs/Plain", "writeOnly": True}, "hunter2", "The value is too short"),
        ({"anyOf": [{"type": "null"}, {"$ref": "#/$defs/Password"}]}, "hunter2", "under any"),
        ({"type": "array", "items": PASSWORD}, ["hunter2"], "The value is too short"),
        ({"type": "array", "prefixItems": [PASSWORD]}, ["hunter2"], "The value is too short"),
        ({"type": "array", "prefixItems": [True], "items": False}, [1, "hunter2"], "allowed"),
        ({"type": "object", "additionalProperties": PASSWORD}, {"k": "hunter2"}, "too short"),
        ({"type": "object", "not": {"required": ["k"]}}, {"k": "hunter2"}, "should not be valid"),
        ({"properties": {"k": False}}, {"k": ["hunter2"]}, "No value is allowed"),
    ],
)
def test_messages_dont_quote_secrets(schema: dict[str, Any], value: Any, message: str) -> None:
    target = target_for({
        "type": "object",
        "properties": {"a": schema},
        "$defs": {"Password": PASSWORD, "Plain": {"type": "string", "minLength": 12}},
    })
    with pytest.raises(FormValidationError, match=message) as exc_info:
        target.validate({"a": value})
    assert "hunter2" not in str(exc_info.value)


def test_messages_quote_other_values() -> None:
    target = target_for({"type": "object", "properties": {"a": {"type": "string", "maxLength": 1}}})
    with pytest.raises(FormValidationError, match="'abc' is too long"):
        target.validate({"a": "abc"})
