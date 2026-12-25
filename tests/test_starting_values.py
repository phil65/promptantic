"""The values of an instance, or a declared default, come back from an unchanged form."""

import asyncio
from collections import deque
from dataclasses import dataclass
import datetime as dt
from enum import Enum
from typing import Annotated, Any, TypedDict
import warnings
from zoneinfo import ZoneInfo, available_timezones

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
    Secret,
    SecretBytes,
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


class Connection(BaseModel):
    name: str
    client: Any = Field(None, exclude=True)


class Connections(BaseModel):
    main: Connection = Connection(name="main", client=object())
    others: list[Connection] = []


@FORMS
async def test_excluded_objects_do_not_keep_the_form_from_opening(form: Any) -> None:
    connections = Connections(others=[Connection(name="a", client=print)])
    values = initial_values(connections)
    assert values == {"main": {"name": "main"}, "others": [{"name": "a"}]}
    result = await form(Connections, values)
    assert (result.main.name, result.others[0].name) == ("main", "a")
    assert (await form(Connections)).main.name == "main"  # the default


class Tree(BaseModel):
    name: str
    children: list[Tree] = []
    parent: Any = Field(None, exclude=True)
    log: Any = Field(None, exclude=True)


def test_excluded_links_back_and_streams_are_left_out() -> None:
    log = iter(["a", "b"])
    root = Tree(name="root", log=log)
    root.children = [Tree(name="child", parent=root)]
    child = {"name": "child", "children": [], "log": None}
    assert initial_values(root) == {"name": "root", "children": [child], "parent": None}
    assert list(log) == ["a", "b"]


class Point(TypedDict):
    x: Annotated[int, Field(alias="X")]


@dataclass
class Size:
    width: Annotated[int, Field(alias="W")]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)

    a: int = Field(0, validation_alias="aIn", serialization_alias="aOut")


class Containers(BaseModel):
    point: Point
    size: Size | None = None
    queue: deque[Frozen] = deque()


@FORMS
async def test_aliases_inside_other_types_are_kept(form: Any) -> None:
    instance = Containers(point={"X": 5}, size=Size(5), queue=deque([Frozen(aIn=5)]))
    values = initial_values(instance)
    assert values == {"point": {"X": 5}, "size": {"W": 5}, "queue": [{"aIn": 5}]}
    assert await form(Containers, values) == instance


def test_a_set_of_models_becomes_a_list() -> None:
    class Unique(BaseModel):
        items: set[Frozen] = {Frozen(aIn=5)}

    assert initial_values(Unique()) == {"items": [{"aIn": 5}]}
    assert target_for(Unique).schema["properties"]["items"]["default"] == [{"aIn": 5}]


def test_unset_fields_of_a_partial_instance_are_left_out() -> None:
    assert initial_values(Record.model_construct(name="n")) == {"id": 0, "name": "n"}


class Job(BaseModel):
    tz: ZoneInfo
    zones: list[ZoneInfo] = []
    timeout: dt.timedelta = dt.timedelta(minutes=1)
    retries: int = 1

    model_config = ConfigDict(ser_json_timedelta="float")


@dataclass
class Shift:
    tz: ZoneInfo
    hours: int = 8


class Blob(BaseModel):
    data: bytes
    parts: list[bytes] = []

    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")


@FORMS
@pytest.mark.skipif("Europe/Berlin" not in available_timezones(), reason="needs tzdata")
async def test_types_that_are_text_in_json_only(form: Any) -> None:
    """Pydantic leaves a ZoneInfo as it is, unless it's dumped for JSON."""
    berlin, rome = ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/Rome")
    job = Job(tz=berlin, zones=[rome], timeout=dt.timedelta(hours=1), retries=5)

    class Plan(BaseModel):
        main: Job = job
        others: list[Job] = [job]
        shift: Shift = Shift(rome, hours=4)

    assert initial_values(job) == {
        "tz": "Europe/Berlin",
        "zones": ["Europe/Rome"],
        "timeout": "PT1H",  # not the number of the JSON dump
        "retries": 5,
    }
    assert await form(Job, initial_values(job)) == job
    plan = Plan(main=Job(tz=rome), others=[], shift=Shift(berlin))
    assert await form(Plan, initial_values(plan)) == plan
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # pydantic warns when it leaves out a default
        assert await form(Plan) == Plan()


@FORMS
async def test_base64_bytes_are_kept(form: Any) -> None:
    class Files(BaseModel):
        blob: Blob = Blob.model_construct(data=b"abcd", parts=[b"\xff\x00"])

    blob = Blob.model_construct(data=b"abcd", parts=[b"\xff\x00", b"efgh"])
    assert await form(Blob, initial_values(blob)) == blob
    assert (await form(Files)).blob == Files().blob


@FORMS
async def test_bytes_that_are_base64_in_output_only(form: Any) -> None:
    """Without ``val_json_bytes``, the base64 text would be taken for the bytes."""

    class Download(BaseModel):
        data: bytes
        parts: list[bytes] = []

        model_config = ConfigDict(ser_json_bytes="base64")

    download = Download(data=b"abcd", parts=[b"efgh"])
    assert await form(Download, initial_values(download)) == download


def test_secret_bytes_are_not_masked() -> None:
    """The JSON dump has only their mask."""

    class Keys(BaseModel):
        key: SecretBytes
        more: set[SecretBytes]

    keys = Keys(key=SecretBytes(b"abc"), more={SecretBytes(b"def")})
    assert initial_values(keys) == {"key": "abc", "more": ["def"]}


@FORMS
async def test_generic_secret_values_are_not_masked(form: Any) -> None:
    class TokenConfig(BaseModel):
        token: Secret[str] = Secret("default-token")
        pin: Secret[int] = Secret(1234)
        more: set[Secret[str]] = {Secret("extra")}

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await form(TokenConfig) == TokenConfig()
    edited = TokenConfig(token=Secret("real"), pin=Secret(9999), more={Secret("k1")})
    assert initial_values(edited) == {"token": "real", "pin": 9999, "more": ["k1"]}
    assert await form(TokenConfig, initial_values(edited)) == edited


async def test_generic_secret_values_are_not_shown() -> None:
    class Config(BaseModel):
        token: Secret[str] = Secret("default-token")
        pin: Secret[int] = Secret(1234)
        other: Secret[str] | None = Secret("other-token")

    shown: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text("\n" * 20)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        original = session.prompt_async

        async def prompt_async(message: Any, **kwargs: Any) -> str:
            shown.append(f"{message} {kwargs.get('is_password')}")
            return await original(message, **kwargs)

        session.prompt_async = prompt_async  # ty: ignore[invalid-assignment]
        form = fill_sequential(Config, session=session, echo=shown.append)
        assert await asyncio.wait_for(form, timeout=10) == Config()
    assert not any(value in "".join(shown) for value in ("default-token", "1234", "other-token"))
    masked = [line for line in shown if "[********]" in line]
    assert len(masked) == len(Config.model_fields)
    assert all("True" in line for line in masked)


async def test_generic_secret_inputs_are_masked() -> None:
    pytest.importorskip("textual")
    from textual.widgets import Input

    from promptantic.textual import FormApp

    class Config(BaseModel):
        name: str = "ada"
        token: Secret[str] = Secret("default-token")
        pin: Secret[int] = Secret(1234)

    app = FormApp(target_for(Config))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [field.password for field in app.query(Input)] == [False, True, True]
