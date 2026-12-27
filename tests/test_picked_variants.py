"""The variant picked in a union decides about the result, not only the entered value."""

import asyncio
from dataclasses import dataclass
import datetime as dt
from enum import IntEnum
import itertools
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    Secret,
    field_validator,
    model_validator,
)
from pydantic_core import core_schema
import pytest

from promptantic.form import FormValidationError, UnionNode, build_form, target_for
from promptantic.form.picked import default_picks
from promptantic.sequential import fill_sequential


class Km(BaseModel):
    value: float


class Miles(BaseModel):
    value: Annotated[float, Field(le=100)]


class Derived(Miles):
    pass


class Card(BaseModel):
    value: float
    bank: str


class Cash(BaseModel):
    value: float


type When = dt.date | str


class Trip(BaseModel):
    distance: Km | Miles
    start: When | None
    legs: list[Km | Miles] = []


async def sequential(target: Any, keys: str, **kwargs: Any) -> tuple[Any, list[str]]:
    lines: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        form = fill_sequential(target, session=session, echo=lines.append, **kwargs)
        return await asyncio.wait_for(form, timeout=10), lines


async def test_picked_in_the_sequential_form() -> None:
    # distance: Miles, 26.2; start: the date; legs: Miles 1, Km 2
    keys = "2\n26.2\n1\n2026-01-01\ny\n2\n1\ny\n1\n2\nn\n"
    result, _ = await sequential(Trip, keys)
    start = dt.date(2026, 1, 1)
    assert result == Trip(
        distance=Miles(value=26.2), start=start, legs=[Miles(value=1), Km(value=2)]
    )
    result, _ = await sequential(Trip, "1\n5\n2\n2026-01-01\nn\n")
    assert result == Trip(distance=Km(value=5), start="2026-01-01")


async def test_picked_ones_are_kept_when_the_form_is_asked_again() -> None:
    class Checked(Trip):
        @model_validator(mode="after")
        def two_legs_at_most(self) -> Checked:
            if len(self.legs) > 2:  # noqa: PLR2004
                raise ValueError("too many")
            return self

    legs = "y\n1\n1\n" + "y\n2\n2\n" + "y\n2\n3\n" + "n\n"  # Km 1, Miles 2, Miles 3
    first = "2\n5\n\n" + legs
    # again: Enter for distance and start, remove the first leg, Enter for the others
    again = "\n\n\n" + "y\nn\ny\ny\n" + "\n\n\n\n" + "n\n"
    result, lines = await sequential(Checked, first + again)
    assert "Please fix:" in lines
    assert result.distance == Miles(value=5)
    assert result.legs == [Miles(value=2), Miles(value=3)]


async def test_picked_in_the_textual_form() -> None:
    pytest.importorskip("textual")
    from textual.widgets import Button, Input, Select

    from promptantic.textual import FormApp

    app = FormApp(target_for(Trip))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        distance, start = app.query(Select)
        distance.value = 1
        start.value = 0
        app.query(Button).filter(".pa-add").first().press()
        await pilot.pause()
        app.query(Select).last().value = 1
        await pilot.pause()
        for field, text in zip(app.query(Input), ("260", "2026-01-01", "3"), strict=True):
            field.value = text
        await pilot.pause()
        app.action_submit()  # too many for Miles: an error, although it would fit Km
        await pilot.pause()
        assert app.is_running
        app.query(Input).first().value = "26"
        app.action_submit()
        await pilot.pause()
    legs = [Miles(value=3)]
    assert app.return_value == Trip(distance=Miles(value=26), start=dt.date(2026, 1, 1), legs=legs)


async def test_the_variant_of_a_starting_value_is_a_guess() -> None:
    initial = {"distance": {"value": 1}, "start": "2026-01-01"}
    result, _ = await sequential(Trip, "\n" * 5, initial=initial)
    assert result == Trip.model_validate(initial)  # as pydantic reads it


@pytest.mark.parametrize(
    ("kind", "index", "value", "expected"),
    [
        (Path | str, 0, "/x", Path("/x")),
        (Path | str, 1, "/x", "/x"),
        (
            UUID | str,
            0,
            "12345678123456781234567812345678",
            UUID(int=0x12345678 * (2**96 + 2**64 + 2**32 + 1)),
        ),
        (int | float, 1, 5, 5.0),
        (Any | int, 1, 5, 5),
        (dict[str, Path] | dict[str, str], 0, {"a": "/x"}, {"a": Path("/x")}),
        (list[dt.date] | list[str], 0, ["2026-01-01"], [dt.date(2026, 1, 1)]),
    ],
)
def test_members_of_other_types(kind: Any, index: int, value: Any, expected: Any) -> None:
    result = target_for(kind).validate(value, {(): (index,)})
    assert repr(result) == repr(expected)


def test_unions_in_unions() -> None:
    class Holder(BaseModel):
        x: Annotated[Km | When, Field(description="a union with a union in it")]
        both: Literal[1] | Km | Annotated[str, Field(min_length=1)] | str

    target = target_for(Holder)
    value = {"x": "2026-01-01", "both": 1}
    node = build_form(target.schema)
    [x, both] = [prop.node for prop in node.properties]
    assert isinstance(x, UnionNode)
    picked = {("x",): (1, 0)} if len(x.variants) == 2 else {("x",): (1,)}  # noqa: PLR2004
    assert target.validate(value, picked).x == dt.date(2026, 1, 1)
    assert isinstance(both, UnionNode)
    assert len(both.variants) == 4  # noqa: PLR2004


def test_issues_of_a_picked_variant() -> None:
    value = {"distance": {"value": 500}, "start": None, "legs": 3}
    with pytest.raises(FormValidationError) as caught:
        target_for(Trip).validate(value, {("distance",): (1,)})
    assert [issue.path for issue in caught.value.issues] == [("distance", "value"), ("legs",)]


def test_the_config_of_the_class_counts() -> None:
    class Strict(BaseModel):
        model_config = ConfigDict(strict=True, regex_engine="python-re")
        code: Annotated[str, Field(pattern=r"^(?!x)")] | dt.date

    class Both(Strict):
        day: dt.date

    both = target_for(Both).validate({"code": "2026-01-01", "day": "2026-01-02"}, {("code",): (1,)})
    assert both == Both(code=dt.date(2026, 1, 1), day=dt.date(2026, 1, 2))
    target = target_for(Strict)
    assert target.validate({"code": "2026-01-01"}, {("code",): (1,)}).code == dt.date(2026, 1, 1)
    assert target.validate({"code": "a"}, {("code",): (0,)}).code == "a"
    with pytest.raises(FormValidationError):
        target.validate({"code": "xa"}, {("code",): (0,)})


class Raw(BaseModel):
    distance: Km | Miles
    pay: Card | Cash

    @model_validator(mode="before")
    @classmethod
    def look_inside(cls, data: Any) -> Any:
        for name in ("distance", "pay"):
            assert data[name]["value"] > 0  # a TypeError for an instance
        return data


def test_validators_that_need_the_plain_value() -> None:
    target = target_for(Raw)
    value = {"distance": {"value": 5}, "pay": {"value": 1, "bank": "b"}}
    expected = Raw.model_validate(value)
    assert expected.distance == Km(value=5)
    # pydantic picks the same ones
    assert target.validate(value, {("distance",): (0,), ("pay",): (0,)}) == expected
    with pytest.raises(FormValidationError, match="can't handle the picked kind") as caught:
        target.validate(value, {("distance",): (1,), ("pay",): (0,)})
    assert [issue.path for issue in caught.value.issues] == [("distance",)]


def test_picks_mean_nothing_for_a_json_schema() -> None:
    schema = {"anyOf": [{"type": "integer"}, {"type": "number"}]}
    assert target_for(schema).validate(5, {(): (1,)}) == 5  # noqa: PLR2004


def no_miles(value: Any) -> Any:
    if isinstance(value, Miles):
        raise ValueError("not in miles")  # noqa: TRY004
    return value


class FieldRejects(BaseModel):
    x: Km | Miles
    day: dt.date

    _check = field_validator("x")(no_miles)


class UnionRejects(BaseModel):
    x: Annotated[Km | Miles, AfterValidator(no_miles)]
    day: dt.date


class ModelRejects(BaseModel):
    x: Km | Miles
    day: dt.date

    @model_validator(mode="after")
    def _check(self) -> ModelRejects:
        no_miles(self.x)
        return self


class StrictRejects(FieldRejects):
    model_config = ConfigDict(strict=True)


class Crashes(BaseModel):
    x: Km | Miles
    day: dt.date

    @field_validator("x")
    @classmethod
    def _check(cls, value: Any) -> Any:
        return value if isinstance(value, Km) else value.unknown  # an AttributeError


@pytest.mark.parametrize("inside", ["", "list", "union"])
@pytest.mark.parametrize(
    "model", [FieldRejects, UnionRejects, ModelRejects, StrictRejects, Crashes]
)
def test_a_validator_that_rejects_the_picked_variant(model: Any, inside: str) -> None:
    """The user gets its error, not a result with another variant."""
    value: Any = {"x": {"value": 5}, "day": "2026-01-01"}
    kind, path = model, ("x",)
    picked: dict[Any, tuple[int, ...]] = {}
    if inside == "list":
        kind, value, path = list[model], [value], (0, "x")
    elif inside == "union":
        kind, picked = model | str, {(): (0,)}
    target = target_for(kind)
    result = target.validate(value, {**picked, path: (0,)})
    assert result == target.validate(value)
    with pytest.raises(FormValidationError, match=r"not in miles|unknown") as caught:
        target.validate(value, {**picked, path: (1,)})
    [issue] = caught.value.issues
    assert issue.path in (path, path[:-1])


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("dates", [False, True])
def test_a_pick_does_not_change_the_other_parts(strict: bool, dates: bool) -> None:
    """They are read as without the pick, also if pydantic reads the whole value as JSON."""

    class Item(BaseModel):
        model_config = ConfigDict(strict=strict)
        x: Km | Miles
        text: str | dt.date
        date: dt.date | str
        number: int | float
        items: list[Km | Miles | dt.date | str]
        pair: tuple[dt.date | str, int]

    class WithDate(Item):
        day: dt.date
        time: dt.time

    text = "2026-01-01"
    items = [{"value": 2}, text, "a"]
    value = {"x": {"value": 1}, "text": text, "date": text, "number": 5, "items": items}
    value |= {"pair": [text, 1]} | ({"day": text, "time": "10:00"} if dates else {})
    target = target_for(WithDate if dates else Item)
    plain = dict(target.validate(value))
    picks: dict[Any, tuple[Any, Any]] = {
        ("x",): (1, Miles(value=1)),
        ("text",): (0, text),
        ("date",): (1, text),
        ("number",): (1, 5.0),
        ("items", 0): (1, Miles(value=2)),
        ("items", 1): (3, text),
        ("pair", 0): (1, text),
    }
    for count in (1, 2):
        for paths in itertools.combinations(picks, count):
            expected = {**plain, "items": list(plain["items"]), "pair": list(plain["pair"])}
            for path in paths:
                part: Any = expected
                for key in path[:-1]:
                    part = part[key]
                part[path[-1]] = picks[path][1]
            expected["pair"] = tuple(expected["pair"])
            result = target.validate(value, {path: (picks[path][0],) for path in paths})
            assert repr(dict(result)) == repr(expected), paths


@dataclass
class Code:
    """Python code has to give an instance of it, only JSON can have the text."""

    text: str

    @classmethod
    def __get_pydantic_core_schema__(cls, _source: Any, _handler: Any) -> Any:
        from_text = core_schema.no_info_after_validator_function(cls, core_schema.str_schema())
        python = core_schema.is_instance_schema(cls)
        return core_schema.json_or_python_schema(json_schema=from_text, python_schema=python)


def test_a_pick_next_to_a_type_that_is_only_read_from_json() -> None:
    class Item(BaseModel):
        x: Km | Miles
        codes: list[Code]
        others: dict[str, Km | Code]

    value = {"x": {"value": 1}, "codes": ["a"], "others": {"b": "b"}}
    result = target_for(Item).validate(value, {("x",): (1,)})
    assert result == Item(x=Miles(value=1), codes=[Code("a")], others={"b": Code("b")})


def test_strict_types_stay_strict() -> None:
    class Item(BaseModel):
        model_config = ConfigDict(strict=True)
        x: Km | Miles
        day: dt.date
        count: Annotated[int, Field(ge=0)]

    value = {"x": {"value": 1}, "day": "2026-01-01", "count": "5"}
    for picked in ({}, {("x",): (1,)}):
        with pytest.raises(FormValidationError) as caught:
            target_for(Item).validate(value, picked)
        assert [issue.path for issue in caught.value.issues] == [("count",)]


class Level(IntEnum):
    LOW = 1


@pytest.mark.parametrize(
    ("kind", "value"),
    [(dt.datetime, "2026-01-01"), (dt.date, "2026-01-01T00:00:00"), (Level, "1")],
)
def test_strict_types_refuse_the_same_texts_next_to_a_pick(kind: Any, value: str) -> None:
    class Item(BaseModel):
        model_config = ConfigDict(strict=True)
        x: Km | Miles
        other: kind

    for picked in ({}, {("x",): (1,)}):
        with pytest.raises(FormValidationError) as caught:
            target_for(Item).validate({"x": {"value": 1}, "other": value}, picked)
        assert [issue.path for issue in caught.value.issues] == [("other",)]


@pytest.mark.parametrize("form", ["sequential", "textual"])
async def test_members_in_named_unions_and_secrets(form: str) -> None:
    class Item(BaseModel):
        model_config = ConfigDict(strict=True)
        day: dt.date = dt.date(2026, 1, 1)
        named: When = "2026-01-01"
        nullable: When | None = "2026-01-01"
        secret: Secret[Km | Miles] = Secret(Miles(value=5))
        inside: Secret[list[Km | Miles]] = Secret([Miles(value=5), Km(value=5)])

    for initial in (None, Item()):
        assert await unchanged(form, Item, initial) == Item()


@pytest.mark.parametrize("index", [2, -1, True, "1", None, 0.0])
def test_a_variant_that_is_not_there(index: Any) -> None:
    value = {"distance": {"value": 5}, "start": None}
    target = target_for(Trip)
    with pytest.raises(ValueError, match="no variant") as caught:
        target.validate(value, {("distance",): (index,)})
    assert not isinstance(caught.value, FormValidationError)
    with pytest.raises(ValueError, match="isn't a union"):
        target.validate(value, {("distance",): (0, 0)})
    # nothing to pick there
    picked = {("start",): (0,), ("other",): (index,), ("distance", "value"): (index,)}
    assert target.validate(value, picked) == Trip.model_validate(value)


def test_only_the_issues_of_the_picked_inner_variant() -> None:
    class Low(BaseModel):
        value: Annotated[float, Field(le=10)]

    class High(BaseModel):
        value: Annotated[float, Field(le=20)]

    type Inner = Low | High

    class Outer(BaseModel):
        x: Inner | str

    for index, name in enumerate(("10", "20")):
        with pytest.raises(FormValidationError, match=name) as caught:
            target_for(Outer).validate({"x": {"value": 50}}, {("x",): (0, index)})
        assert [issue.path for issue in caught.value.issues] == [("x", "value")]


class Two(BaseModel):
    x: str | int = "hello"
    y: Km | Miles = Miles(value=5)
    other: int

    @model_validator(mode="after")
    def _check(self) -> Two:
        if self.other <= 0:
            raise ValueError("too low")
        return self


async def test_a_pick_without_a_value_is_forgotten() -> None:
    # pick the integer, but enter none, so the default stays; other: 0 is an error
    first = "2\n\n" + "\n\n" + "0\n"
    result, lines = await sequential(Two, first + "\n\n" + "\n\n" + "5\n")
    assert "Please fix:" in lines
    assert result == Two(other=5)


type Kinds = dict[str, tuple[Any, list[Any]]]
UNIONS: Kinds = {  # the type, and a value of each member
    "classes": (Km | Miles, [Km(value=5), Miles(value=5)]),
    "dates": (dt.date | str, [dt.date(2026, 1, 1), "2026-01-01"]),
    "numbers": (int | float, [5, 5.0]),
    "paths": (str | Path, ["x", Path("x")]),
    "lists": (list[Km] | list[Miles], [[Km(value=5)], [Miles(value=5)]]),
    "maps": (
        dict[str, str] | dict[str, dt.date],
        [{"a": "2026-01-01"}, {"a": dt.date(2026, 1, 1)}],
    ),
    "nested": ((Km | Miles) | str, [Miles(value=5), "a"]),
    "named": (Km | When, [dt.date(2026, 1, 1), "2026-01-01"]),
    "derived": (Miles | Derived, [Miles(value=5), Derived(value=5)]),
}


@pytest.mark.parametrize(
    ("form", "strict"), [("sequential", False), ("sequential", True), ("textual", True)]
)
@pytest.mark.parametrize("name", UNIONS)
async def test_an_unchanged_form_keeps_the_members(name: str, form: str, strict: bool) -> None:
    """For defaults, what factories give, and starting instances: wherever the union is."""
    kind, values = UNIONS[name]
    orders = list(itertools.permutations(values, 2))
    for value, other in orders if form == "sequential" else orders[-1:]:  # that one is slow

        class Inner(BaseModel):
            model_config = ConfigDict(strict=strict)
            deep: kind = value

        class Item(BaseModel):
            model_config = ConfigDict(strict=strict)
            day: dt.date = dt.date(2026, 1, 1)
            plain: kind = value
            nullable: kind | None = value
            made: kind | None = Field(default_factory=lambda value=value: value)
            many: list[kind] = [value, other, value]
            made_list: list[kind] = Field(default_factory=lambda value=value: [value])
            by_key: dict[str, kind] = {"a": other, "b": value}
            pair: tuple[kind, kind] = (value, other)
            inner: Inner = Inner()
            hidden: kind = Field(value, json_schema_extra={"readOnly": True})

        change = {"plain": other, "nullable": None, "made": other, "many": [other, value]}
        change |= {"by_key": {"c": value}, "pair": (other, value), "hidden": other}
        for initial in (None, Item(**change, inner=Inner(deep=other))):
            expected = Item() if initial is None else initial
            assert repr(await unchanged(form, Item, initial)) == repr(expected)


async def unchanged(form: str, target: Any, initial: Any) -> Any:
    if form == "sequential":
        return (await sequential(target, "\n" * 100, initial=initial))[0]
    pytest.importorskip("textual")
    from promptantic.textual import FormApp

    app = FormApp(target_for(target), initial=initial)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    return app.return_value


@pytest.mark.parametrize("form", ["sequential", "textual"])
async def test_members_in_other_starting_values(form: str) -> None:
    class Holder(BaseModel):
        root: RootModel[Km | Miles]
        legs: dict[str, list[Trip]]

    trip = Trip(distance=Miles(value=1), start="2026-01-01", legs=[Miles(value=2)])
    holder = Holder(root=RootModel[Km | Miles](Miles(value=3)), legs={"a": [trip]})
    assert repr(await unchanged(form, Holder, holder)) == repr(holder)
    assert repr(await unchanged(form, list[Trip], [trip])) == repr([trip])
    # a mapping: the objects in it can tell, not the data
    mixed = {"distance": Miles(value=5), "start": None, "legs": [{"value": 1}]}
    expected = Trip(distance=Miles(value=5), start=None, legs=[Km(value=1)])
    assert repr(await unchanged(form, Trip, mixed)) == repr(expected)


async def test_members_in_a_long_list() -> None:
    legs = [Miles(value=i % 7) for i in range(300)]  # edited as JSON
    trip = Trip(distance=Km(value=1), start=None, legs=legs)
    assert await unchanged("textual", Trip, trip) == trip


async def test_the_member_of_a_starting_instance_can_be_changed() -> None:
    initial = Two(y=Miles(value=5), other=1)
    result, _ = await sequential(Two, "\n\n" + "1\n7\n" + "\n", initial=initial)
    assert result == Two(y=Km(value=7), other=1)
    pytest.importorskip("textual")
    from textual.widgets import Input, Select

    from promptantic.textual import FormApp

    app = FormApp(target_for(Two), initial=initial)
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        kind = list(app.query(Select))[1]
        assert kind.value == 1
        kind.value = 0
        await pilot.pause()
        list(app.query(Input))[1].value = "7"
        app.action_submit()
        await pilot.pause()
    assert app.return_value == result


def test_a_schema_cannot_say_which_members_a_default_has() -> None:
    kinds = [{"type": "integer"}, {"type": "number"}]
    for picks in ({"": [1]}, [1], 5):
        schema = {"anyOf": kinds, "default": 5, "x-default-picks": picks, "x-default-object": 0}
        assert default_picks(build_form(target_for(schema).form_schema())) == {}
