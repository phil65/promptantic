"""The values of an instance, or a declared default, come back from an unchanged form."""

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
from decimal import Decimal
from enum import Enum
import itertools
from typing import Annotated, Any, ClassVar, Literal, TypedDict
import warnings
from zoneinfo import ZoneInfo, available_timezones

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    Json,
    PlainSerializer,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
    WithJsonSchema,
    field_serializer,
    model_serializer,
)
from pydantic.alias_generators import to_camel
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic.errors import PydanticInvalidForJsonSchema
import pytest

from promptantic import SKIP_PROMPT_KEY
from promptantic.form import (
    FormCancelledError,
    FormValidationError,
    ObjectNode,
    build_form,
    starting_value,
    target_for,
)
from promptantic.generator import initial_values
from promptantic.sequential import fill_sequential


async def sequential(target: Any, initial: Any = None) -> Any:
    """The form's result with every prompt accepted as it is."""
    with create_pipe_input() as pipe:
        pipe.send_text("\n" * 100)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        form = fill_sequential(target, session=session, initial=initial, echo=lambda _: None)
        return await asyncio.wait_for(form, timeout=10)


async def textual(target: Any, initial: Any = None) -> Any:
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


@FORMS
async def test_none_in_any_field_is_kept(form: Any) -> None:
    class Row(BaseModel):
        value: Any
        fallback: Any = 5
        items: list[Any] = []
        mapping: dict[str, Any] = {}

    row = Row(value=None, fallback=None, items=[None, 1], mapping={"k": None})
    assert await form(Row, initial_values(row)) == row


@FORMS
async def test_root_model_and_json_fields_can_be_edited(form: Any) -> None:
    class Numbers(RootModel[list[int]]):
        pass

    class Count(RootModel[int]):
        pass

    class Job(BaseModel):
        args: Json
        default_obj: Json = {"k": 1}
        text: Json = "hello"
        nothing: Json = None

    numbers = Numbers([1, 2])
    assert await form(Numbers, initial_values(numbers)) == numbers
    assert await form(list[int], [3, 4]) == [3, 4]
    assert await form(Count, initial_values(Count(7))) == Count(7)

    job = Job(args='{"a": 1}', text='"hi"', nothing="null")
    assert await form(Job, initial_values(job)) == job


@FORMS
async def test_starting_values_can_be_objects(form: Any) -> None:
    class Item(BaseModel):
        name: str = "bob"
        day: dt.date = dt.date(2026, 1, 1)

    item = Item(name="alice", day=dt.date(2026, 12, 24))
    assert await form(Item, {"name": "alice", "day": item.day}) == item
    assert await form(Item, item) == item
    assert await form(list[Item], [item]) == [item]
    assert await form(list[int], (1, 2)) == [1, 2]


@FORMS
async def test_empty_text_is_kept(form: Any) -> None:
    class Item(BaseModel):
        name: str = "bob"
        nick: str
        code: Annotated[str, Field(min_length=2)] = ""  # a default isn't validated

    item = Item(name="", nick="")
    assert await form(Item, initial_values(item)) == item
    assert await form(Item, {"nick": "x"}) == Item(nick="x")


@FORMS
async def test_non_finite_float_default_or_initial_is_kept(form: Any) -> None:
    class Rule(BaseModel):
        limit: Annotated[float, Field(multiple_of=0.5)] = float("inf")
        floor: float = 0.0

    assert await form(Rule) == Rule(limit=float("inf"), floor=0.0)
    edited = Rule(limit=float("-inf"), floor=float("inf"))
    assert await form(Rule, initial_values(edited)) == edited


@FORMS
async def test_decimal_keeps_exact_precision_and_trailing_zeros(form: Any) -> None:
    class Invoice(BaseModel):
        amount: Decimal = Decimal("1.1000")
        big: Decimal = Decimal("12345678901234567890.12")
        opt: Decimal | None = None

    result = await form(Invoice)
    assert result == Invoice()
    assert str(result.amount) == "1.1000"
    assert str(result.big) == "12345678901234567890.12"
    edited = Invoice(
        amount=Decimal("0.0100"), big=Decimal("99999999999999999999.99"), opt=Decimal("2.50")
    )
    result = await form(Invoice, initial_values(edited))
    assert result == edited
    assert str(result.amount) == "0.0100"
    assert str(result.big) == "99999999999999999999.99"
    assert str(result.opt) == "2.50"


@FORMS
async def test_list_of_literals_keeps_order_and_duplicates(form: Any) -> None:
    class Steps(BaseModel):
        steps: list[Literal["a", "b", "c"]] = ["c", "a", "c"]
        picks: set[Literal["a", "b", "c"]] = {"a", "c"}

    result = await form(Steps)
    assert result == Steps()
    assert result.steps == ["c", "a", "c"]


@FORMS
async def test_deque_of_literals_keeps_order_and_duplicates(form: Any) -> None:
    class Steps(BaseModel):
        steps: deque[Literal["a", "b", "c"]] = deque(["c", "a", "c"])

    assert await form(Steps) == Steps()


@FORMS
async def test_tuples_of_older_drafts(form: Any) -> None:
    items = {
        "type": "array",
        "items": [{"type": "string"}],
        "additionalItems": {"type": "integer"},
    }
    schema = {"type": "object", "properties": {"cmd": items}}
    assert await form(schema, {"cmd": ["resize", 80, 24]}) == {"cmd": ["resize", 80, 24]}
    with pytest.raises(FormValidationError, match="cmd/1: 'x' is not of type 'integer'"):
        target_for(schema).validate({"cmd": ["resize", "x"]})
    items["additionalItems"] = False
    with pytest.raises(FormValidationError, match="cmd: Items that aren't allowed"):
        target_for(schema).validate({"cmd": ["resize", 80]})


async def test_generic_secret_values_are_not_shown() -> None:
    class Config(BaseModel):
        token: Secret[str] = Secret("default-token")
        pin: Secret[int] = Secret(1234)
        other: Secret[str] | None = Secret("other-token")

    shown: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text("\n" * 100)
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


class Priority(Enum):
    LOW = 1
    HIGH = 2


class Account(BaseModel):
    password: SecretStr
    color: Color = Color.RED
    priorities: set[Priority] = set()
    raw: bytes = b"x"
    size: tuple[int, ...] = ()
    parts: dict[str, Part] = {}


@FORMS
async def test_starting_values_from_model_dump(form: Any) -> None:
    account = Account(
        password=SecretStr("real"),
        color=Color.BLUE,
        priorities={Priority.HIGH},
        raw=b"ab",
        size=(1, 2),
        parts={"a": Part(part_no=4)},
    )
    assert await form(Account, account.model_dump(by_alias=True)) == account
    assert await form(Account, dict(account)) == account


def test_starting_values_without_a_json_form_are_kept() -> None:
    client = object()
    values = {"client": client, "nested": [{"color": Color.RED, "client": client}]}
    expected = {"client": client, "nested": [{"color": "red", "client": client}]}
    assert starting_value(values) == expected


class Rate(Enum):
    LOW = Decimal("0.07")
    STANDARD = Decimal("0.19")


class Holiday(Enum):
    NEW_YEAR = dt.date(2027, 1, 1)
    CHRISTMAS = dt.date(2026, 12, 25)


class Corner(Enum):
    LEFT = (0, 1)
    RIGHT = (1, 1)


class Kind(Enum):
    CARD = "card"
    CASH = "cash"


class Card(BaseModel):
    kind: Literal[Kind.CARD] = Kind.CARD
    number: str = "1"


class Cash(BaseModel):
    kind: Literal[Kind.CASH] = Kind.CASH
    amount: Annotated[int, Field(ge=1)] = 2


class Payment(BaseModel):
    tagged: Annotated[Card | Cash, Field(discriminator="kind")] = Cash()
    untagged: Card | Cash = Cash()
    kind: Literal[Kind.CARD] | Literal[Kind.CASH] | None = Kind.CASH  # noqa: PYI030
    rate: Rate = Rate.STANDARD
    rates: list[Rate] = [Rate.LOW, Rate.LOW]
    by_kind: dict[Kind, Rate] = {Kind.CARD: Rate.LOW}
    pair: tuple[Rate, Corner] = (Rate.LOW, Corner.RIGHT)
    corners: tuple[Corner, ...] = (Corner.RIGHT, Corner.LEFT)
    holidays: set[Holiday] = {Holiday.CHRISTMAS}
    mode: Literal[b"r", b"w"] = b"w"


@FORMS
async def test_choices_of_values_that_json_does_not_have(form: Any) -> None:
    assert await form(Payment) == Payment()
    edited = Payment(tagged=Card(number="5"), kind=None, rate=Rate.LOW, holidays=set())
    assert await form(Payment, edited) == edited
    assert await form(Rate, Rate.STANDARD) == Rate.STANDARD


def test_errors_next_to_an_enum_tag() -> None:
    value = {"tagged": {"kind": "cash", "amount": 0}, "rate": "0.07"}
    with pytest.raises(FormValidationError) as caught:
        target_for(Payment).validate(value)
    assert [issue.path for issue in caught.value.issues] == [("tagged", "cash", "amount")]


def _join(value: list[str]) -> str:
    return ",".join(value)


def _split(value: Any) -> Any:
    return value.split("+") if isinstance(value, str) else value


class Report(BaseModel):
    tags: list[str]
    labels: Annotated[list[str], PlainSerializer(_join)]
    text_tags: Annotated[
        tuple[str, ...],
        BeforeValidator(_split),
        PlainSerializer("+".join),
        WithJsonSchema({"type": "string"}),
    ]
    day: dt.date
    seconds: float
    token: SecretStr
    rate: Rate = Rate.LOW

    @field_serializer("tags")
    def _tags(self, value: list[str]) -> str:
        return ",".join(value)

    @field_serializer("day")
    def _day(self, value: dt.date) -> str:
        return value.strftime("%d/%m/%Y")

    @field_serializer("seconds")
    def _seconds(self, value: float) -> int:
        return round(value)


class Summary(BaseModel):
    count: int = 1

    @model_serializer
    def _all(self) -> dict[str, str]:
        return {"count": f"{self.count} items"}


@FORMS
async def test_serializers_do_not_change_the_value(form: Any) -> None:
    class Folder(BaseModel):
        report: Report
        summaries: list[Summary]

    report = Report(
        tags=["a", "b"],
        labels=["c", "d"],
        text_tags=("e", "f"),
        day=dt.date(2026, 2, 3),
        seconds=1.4,
        token=SecretStr("real"),
    )
    folder = Folder(report=report, summaries=[Summary(count=4)])
    assert initial_values(folder)["report"]["text_tags"] == "e+f"  # the field is a text
    assert await form(Folder, initial_values(folder)) == folder


@FORMS
async def test_a_field_that_is_not_asked_can_have_any_type(form: Any) -> None:
    @pydantic_dataclass
    class Hook:
        on_done: Callable[[], Any] = Field(default=print, json_schema_extra={SKIP_PROMPT_KEY: True})

    class Task(BaseModel):
        name: str = "x"
        callback: Callable[[], Any] = Field(default=print, json_schema_extra={"readOnly": True})
        hook: Hook = Field(default_factory=Hook)

    assert await form(Task) == Task()
    edited = Task(name="y", callback=repr, hook=Hook(max))
    assert await form(Task, edited) == edited
    assert await form(Task, initial_values(edited)) == edited


def test_a_field_that_is_asked_needs_a_json_schema() -> None:
    class Task(BaseModel):
        callback: Callable[[], Any] = print

    with pytest.raises(PydanticInvalidForJsonSchema):
        target_for(Task)


class Flags(BaseModel):
    number: Literal[False, 0, True, 1] = 0
    truth: Literal[0, False, 1, True] = True


@FORMS
async def test_choices_tell_numbers_from_booleans(form: Any) -> None:
    assert repr(await form(Flags)) == repr(Flags())  # not ==, as True == 1
    schema = {
        "type": "object",
        "properties": {
            "picks": {"type": "array", "items": {"enum": [0, False, 1, True]}, "uniqueItems": True},
            "either": {"anyOf": [{"enum": [0, 1]}, {"type": "boolean"}]},
        },
    }
    values = {"picks": [False, 1], "either": True}
    assert repr(await form(schema, values)) == repr(values)


@FORMS
async def test_keys_that_match_a_pattern_are_kept(form: Any) -> None:
    patterns = {"^S_": {"type": "string"}, "^I_": {"type": "integer"}, "^S_x": False}
    pattern_keys = {"type": "object", "patternProperties": patterns}
    values = {"S_a": "x", "I_a": 5}
    # the other keys can have anything, or what additionalProperties says
    assert await form(pattern_keys, {**values, "a": 5}) == {**values, "a": 5}
    schema = {**pattern_keys, "additionalProperties": {"type": "string"}}
    assert await form(schema, {**values, "a": "5"}) == {**values, "a": "5"}
    schema["additionalProperties"] = False
    assert await form({**schema, "minProperties": 1}, values) == values
    # next to declared properties there's no question for them, others are dropped as before
    schema["properties"] = {"name": {"type": "string"}}
    values["name"] = "n"
    assert await form(schema, {**values, "other": 1, "S_x": "y"}) == values


class Notes(BaseModel):
    note: Annotated[str, Field(min_length=0)] | None = None
    given: Annotated[str, Field(min_length=0)] | None
    text: str | None = ""
    day: dt.date | None


@FORMS
async def test_none_and_empty_text_are_kept_apart(form: Any) -> None:
    unset = Notes(given=None, day=None)
    assert await form(Notes) == unset
    assert await form(Notes, unset) == unset
    # "" is no date: null, rather than an error
    empty = {"note": "", "given": "", "text": "", "day": ""}
    assert await form(Notes, empty) == Notes(note="", given="", text="", day=None)


STREET = {"type": "object", "properties": {"street": {"type": "string"}}, "required": ["street"]}
OPTIONAL = {
    "object": STREET,
    "picks": {"type": "array", "minItems": 1, "items": {"enum": ["a", "b"]}},
    "list": {"type": "array", "minItems": 1, "items": {"type": "string"}},
    "tuple": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}]},
    "map": {"type": "object", "additionalProperties": {"type": "string"}, "minProperties": 1},
    "boolean": {"type": "boolean"},
    "union": {"anyOf": [{"type": "boolean"}, STREET]},
}


@FORMS
@pytest.mark.parametrize("kind", OPTIONAL)
async def test_optional_parts_can_be_left_out(form: Any, kind: str) -> None:
    schema = {"type": "object", "properties": {"x": OPTIONAL[kind]}}
    assert await form(schema) == {}


@FORMS
async def test_optional_parts_keep_what_is_given(form: Any) -> None:
    schema = {
        "type": "object",
        "properties": {
            **OPTIONAL,
            "flag": {"type": "boolean", "default": False},
            "pair": {"type": "array", "prefixItems": [{}], "default": [None]},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    }
    assert await form(schema) == {"flag": False, "pair": [None]}
    values = {
        "object": {"street": "s"},
        "picks": ["b"],
        "list": ["l"],
        "tuple": [1, "t"],
        "map": {"k": "v"},
        "boolean": False,
        "union": {"street": "u"},
        "flag": True,
        "pair": [2],
        "tags": ["g"],
    }
    assert await form(schema, values) == values


@FORMS
async def test_boolean_with_a_default_factory(form: Any) -> None:
    class Flag(BaseModel):
        on: bool = Field(default_factory=lambda: True)

    assert await form(Flag) == Flag(on=True)
    assert await form(Flag, {"on": False}) == Flag(on=False)


ITEM = {"type": "integer"}
KINDS: dict[str, tuple[Any, Any]] = {  # the schema, and a value
    "text": ({"type": "string"}, "a"),
    "any length": ({"type": "string", "minLength": 0}, "a"),
    "date": ({"type": "string", "format": "date"}, "2026-01-02"),
    "integer": (ITEM, 5),
    "boolean": ({"type": "boolean"}, False),
    "choice": ({"enum": ["a", "b"]}, "b"),
    "any": ({"description": "JSON"}, [1]),
    "picks": ({"type": "array", "items": {"enum": ["a", "b"]}}, ["b"]),
    "some picks": ({"type": "array", "items": {"enum": ["a", "b"]}, "minItems": 1}, ["b"]),
    "list": ({"type": "array", "items": ITEM}, [5]),
    "some items": ({"type": "array", "items": ITEM, "minItems": 1}, [5]),
    "pair": ({"type": "array", "prefixItems": [{"type": "boolean"}, ITEM]}, [True, 5]),
    "map": ({"type": "object", "additionalProperties": ITEM}, {"k": 5}),
    "patterns": ({"patternProperties": {"^I_": ITEM}}, {"I_a": 5, "other": "x"}),
    "object": ({"properties": {"n": ITEM}, "required": ["n"]}, {"n": 5}),
    "union": ({"anyOf": [{"type": "boolean"}, ITEM, {"properties": {"n": ITEM}}]}, {"n": 5}),
}


@FORMS
@pytest.mark.parametrize("kind", KINDS)
async def test_an_unchanged_form_changes_nothing(form: Any, kind: str) -> None:
    """Values stay as they are, and none is added: for every way a property can start."""
    schema, value = KINDS[kind]
    empty = {str: "", list: [], dict: {}}.get(type(value))
    properties: dict[str, Any] = {}
    initial: dict[str, Any] = {}
    expected: dict[str, Any] = {}
    required = []
    for nullable, is_required in itertools.product((False, True), repeat=2):
        node = {"anyOf": [schema, {"type": "null"}]} if nullable else schema
        starts = [value]
        if nullable or kind == "any":
            starts.append(None)
        if empty is not None and kind in ("text", "any length", "picks", "list", "map"):
            starts.append(empty)
        cases = [(f"{how} {start}", how, start) for start in starts for how in ("given", "default")]
        if nullable or not is_required:
            cases.append(("nothing", "", None))
        for case, how, start in cases:
            name = f"{case}{' nullable' * nullable}{' required' * is_required}"
            properties[name] = {**node, "default": start} if how == "default" else node
            if how == "given":
                initial[name] = start
            if is_required:
                required.append(name)
            if how or is_required:
                expected[name] = start
    target = {"type": "object", "properties": properties, "required": required}
    assert target_for(target).validate(expected) == expected
    assert await form(target, initial) == expected


REFUSED = object()


async def picked_and_left_empty(target: Any) -> tuple[Any, Any]:
    """The results of both forms if the first kind is picked, and nothing entered in it."""
    pytest.importorskip("textual")
    from textual.widgets import Select

    from promptantic.textual import FormApp

    with create_pipe_input() as pipe:
        pipe.send_text("1\n" + "\n" * 30 + "\x04")  # Ctrl-D: an empty answer isn't accepted
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        form = fill_sequential(target, session=session, echo=lambda _: None)
        try:
            asked = await asyncio.wait_for(form, timeout=10)
        except FormCancelledError:
            asked = REFUSED
    app = FormApp(target_for(target))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query(Select).first().value = 0
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        shown = REFUSED if app.is_running else app.return_value
    return asked, shown


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("kind", [kind for kind in KINDS if kind != "boolean"])  # off: no
async def test_a_variant_that_was_picked_and_left_empty(kind: str, required: bool) -> None:
    """Only inputs without a value can be left out; the others are empty, or an error."""
    other = {"type": "object", "properties": {"z": {"type": "string"}}, "required": ["z"]}
    schema = {"type": "object", "properties": {"x": {"anyOf": [KINDS[kind][0], other]}}}
    if required:
        schema["required"] = ["x"]
    empty: dict[str, Any] = {"any length": "", "picks": [], "list": [], "map": {}, "patterns": {}}
    inputs = {"text", "date", "integer", "choice", "any", "union"}
    expected = {"x": empty[kind]} if kind in empty else REFUSED
    if kind in inputs and not required:
        expected = {}
    asked, shown = await picked_and_left_empty(schema)
    assert asked == expected
    # its first kind is a boolean, which is a switch there
    assert shown == ({"x": False} if kind == "union" and required else expected)


@FORMS
@pytest.mark.parametrize(
    ("kind", "value"),
    [
        (str, "a"),
        (int, 5),
        (bool, True),
        (Literal["a", "b"], "b"),
        (list[int], [5]),
        (set[Literal["a", "b"]], {"b"}),
        (tuple[bool, str], (True, "a")),
        (dict[str, int], {"k": 5}),
        (Creds, Creds(userName="u", password=SecretStr("p"))),
        (int | Creds, 5),
    ],
)
async def test_an_unchanged_instance_stays_as_it_is(form: Any, kind: Any, value: Any) -> None:
    class Item(BaseModel):
        plain: kind = value
        nullable: kind | None = value
        none: kind | None = None
        needed: kind | None

    for item in (
        Item(needed=None),
        Item(needed=value),
        Item(nullable=None, none=value, needed=value),
    ):
        assert await form(Item, item) == item


class Made(BaseModel):
    """Fields whose default is made by a function."""

    calls: ClassVar[list[str]] = []

    @staticmethod
    def make(name: str, value: Any) -> Any:
        def factory() -> Any:
            Made.calls.append(name)
            if value is OSError:
                raise OSError
            return value

        return Field(default_factory=factory)

    tags: list[str] = make("tags", ["a", "b"])
    limits: dict[str, int] = make("limits", {"cpu": 1})
    keys: list[SecretStr] = make("keys", [SecretStr("s")])
    note: str | None = make("note", "n")
    home: Creds | None = make("home", Creds(userName="u", password=SecretStr("p")))
    nothing: int | None = make("nothing", None)
    number: int = make("number", 7)
    fails: list[int] = make("fails", OSError)
    given: list[int] = Field(default_factory=lambda data: [data["number"]])


def test_factory_defaults_are_made_for_each_form() -> None:
    Made.calls.clear()
    target = target_for(Made)
    assert Made.calls == []
    node = build_form(target.form_schema())
    assert isinstance(node, ObjectNode)
    defaults = {p.name: p.node.meta.default for p in node.properties if p.node.meta.has_default}
    assert defaults == {
        "tags": ["a", "b"],
        "limits": {"cpu": 1},
        "keys": ["s"],
        "note": "n",
        "home": {"userName": "u", "password": "p"},
        "nothing": None,
    }
    called = ["tags", "limits", "keys", "note", "home", "nothing", "fails"]
    assert Made.calls == called
    target.form_schema()
    assert Made.calls == called * 2
    schema = {"properties": {"a": {"x-default-factory": 0}}}  # means nothing here
    assert target_for(schema).form_schema() == schema


@FORMS
async def test_values_of_default_factories_are_kept(form: Any) -> None:
    class Works(Made):
        fails: list[int] = Field(default_factory=lambda: [1])

    result = await form(Works)
    assert result.model_dump() == Works().model_dump()
    assert result.model_fields_set == set(Works.model_fields) - {"number", "given"}
    with pytest.raises(OSError):  # pydantic's call isn't caught  # noqa: PT011
        await form(Made)


class Km(BaseModel):
    value: float


class Miles(BaseModel):
    value: float


def _no_miles(value: Any) -> Any:
    if isinstance(value, Miles):
        raise ValueError("no miles")  # noqa: TRY004
    return value


def _doubled(value: list[int]) -> list[int]:
    return value * 2


FACTORIES: dict[str, tuple[Any, Any, bool]] = {  # the type, the value, and if it's shown
    "text": (str | None, "a", True),
    "empty text": (str | None, "", True),
    "none": (str | None, None, True),
    "text that's too short": (Annotated[str, Field(min_length=2)] | None, "", False),
    "empty list": (list[int], [], True),
    "list that's too short": (Annotated[list[int], Field(min_length=2)], [1], False),
    "another type": (list[int], (1, 2), False),
    "changed by a validator": (Annotated[list[int], AfterValidator(_doubled)], [1], False),
    "rejected": (Annotated[Km | Miles | None, AfterValidator(_no_miles)], Miles(value=5), False),
    "first member": (Km | Miles | None, Km(value=5), True),
    "other member": (Km | Miles | None, Miles(value=5), False),
    "other member in a list": (list[Km | Miles], [Km(value=1), Miles(value=5)], False),
    "other member in a map": (dict[str, Km | Miles], {"a": Miles(value=5)}, False),
    "date": (dt.date | None, dt.date(2026, 1, 1), True),
    "text like a date": (dt.date | str | None, "2026-01-01", False),
    "date or text": (dt.date | str | None, dt.date(2026, 1, 1), False),
    "float": (int | float | None, 5.0, True),
    "set": (set[int], {1, 2}, True),
}


@FORMS
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("name", FACTORIES)
async def test_an_unchanged_form_keeps_what_a_factory_gives(
    form: Any, name: str, strict: bool
) -> None:
    kind, value, shown = FACTORIES[name]
    made: list[Any] = []

    def factory() -> Any:
        made.append(value)
        return value

    class Item(BaseModel):
        model_config = ConfigDict(strict=strict)
        day: dt.date = dt.date(2026, 1, 1)
        x: kind = Field(default_factory=factory)

    result = await form(Item)
    assert repr(result.x) == repr(value)
    assert ("x" in result.model_fields_set) is shown
    if shown:
        assert len(made) == 1  # otherwise pydantic makes another one
