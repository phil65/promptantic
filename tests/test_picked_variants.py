"""The variant picked in a union decides about the result, not only the entered value."""

import asyncio
import datetime as dt
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import pytest

from promptantic.form import FormValidationError, UnionNode, build_form, target_for
from promptantic.sequential import fill_sequential


class Km(BaseModel):
    value: float


class Miles(BaseModel):
    value: Annotated[float, Field(le=100)]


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


def test_validators_that_need_the_plain_value() -> None:
    class Raw(Trip):
        @model_validator(mode="before")
        @classmethod
        def look_inside(cls, data: Any) -> Any:
            assert data["distance"]["value"] > 0  # a TypeError for an instance
            return data

        @field_validator("start")
        @classmethod
        def same(cls, value: Any) -> Any:
            return value

    result = target_for(Raw).validate(
        {"distance": {"value": 5}, "start": None}, {("distance",): (1,)}
    )
    assert result.distance == Km(value=5)  # pydantic's own pick


def test_picks_mean_nothing_for_a_json_schema() -> None:
    schema = {"anyOf": [{"type": "integer"}, {"type": "number"}]}
    assert target_for(schema).validate(5, {(): (1,)}) == 5  # noqa: PLR2004
