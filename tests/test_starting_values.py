"""The values of an instance, or a declared default, come back from an unchanged form."""

import asyncio
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
)
from pydantic.alias_generators import to_camel
import pytest

from promptantic import SKIP_PROMPT_KEY
from promptantic.form import build_form, target_for
from promptantic.generator import initial_values
from promptantic.sequential import fill_sequential


async def sequential(target: type[Any], initial: dict[str, Any] | None = None) -> Any:
    """The form's result with every prompt accepted as it is."""
    with create_pipe_input() as pipe:
        pipe.send_text("\n" * 20)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        form = fill_sequential(target, session=session, initial=initial, echo=lambda _: None)
        return await asyncio.wait_for(form, timeout=10)


async def textual(target: type[Any], initial: dict[str, Any] | None = None) -> Any:
    pytest.importorskip("textual")
    from promptantic.textual import FormApp

    app = FormApp(target_for(target), initial=initial)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    return app.return_value


FORMS = pytest.mark.parametrize("form", [sequential, textual])


class Creds(BaseModel):
    user: str = Field(alias="userName")
    password: SecretStr


@dataclass
class Login:
    password: SecretStr


class Service(BaseModel):
    db: Creds = Creds(userName="u", password=SecretStr("real"))
    login: Login = Login(SecretStr("real"))
    all: list[Creds] = [Creds(userName="u", password=SecretStr("real"))]


@FORMS
async def test_secrets_in_defaults_are_kept(form: Any) -> None:
    assert await form(Service) == Service()


class Record(BaseModel):
    id: int = Field(0, json_schema_extra={SKIP_PROMPT_KEY: True})
    created: str = Field(json_schema_extra={"readOnly": True})
    name: str = "x"


class Records(BaseModel):
    latest: Record


@FORMS
async def test_fields_not_asked_keep_the_value_of_the_instance(form: Any) -> None:
    records = Records(latest=Record(id=99, created="2026", name="y"))
    assert await form(Records, initial_values(records)) == records


class Color(Enum):
    RED = "red"
    BLUE = "blue"


class Part(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    part_no: int = 0


class Aliases(BaseModel):
    a: int = Field(1, validation_alias="aIn")
    b: int = Field(1, serialization_alias="bOut")
    c: str = Field("default", exclude=True)
    d: int = Field(1, validation_alias=AliasChoices(AliasPath("x", 0), AliasPath("dIn"), "d2"))
    e: int = Field(1, alias="E")
    color: Color = Field(Color.RED, exclude=True)
    parts: list[Part] = Field([], serialization_alias="partsOut")


@FORMS
async def test_aliased_and_excluded_fields_are_kept(form: Any) -> None:
    instance = Aliases(aIn=2, b=2, c="other", dIn=2, E=2, color=Color.BLUE, parts=[Part(part_no=2)])
    values = initial_values(instance)
    node = build_form(target_for(Aliases).schema)
    assert list(values) == [prop.name for prop in node.properties]
    assert await form(Aliases, values) == instance


def test_initial_values_are_json_like() -> None:
    class Extra(BaseModel):
        model_config = ConfigDict(extra="allow", validate_by_alias=False, validate_by_name=True)

        name: str = Field(alias="Name")
        pair: tuple[Color, bytes] = (Color.RED, b"x")
        numbers: list[Annotated[complex, PlainSerializer(str)]] = [1j]

    values = initial_values(Extra(name="n", other=Creds(userName="u", password="p")))
    assert values == {
        "name": "n",
        "pair": ["red", "x"],
        "numbers": ["1j"],
        "other": {"userName": "u", "password": "p"},
    }
