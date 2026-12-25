import datetime as dt

from pydantic import BaseModel, ConfigDict
import pytest
from textual.widgets import Input, Static

from promptantic.form import target_for
from promptantic.textual import FormApp


@pytest.mark.parametrize("strict", [False, True])
async def test_digits_are_no_date(strict: bool) -> None:
    class Event(BaseModel):
        model_config = ConfigDict(strict=strict)

        when: dt.datetime

    app = FormApp(target_for(Event))
    async with app.run_test() as pilot:
        when = app.query_one(Input)
        when.value = "20261126"  # a Unix timestamp for pydantic
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert app.is_running
        assert "Not a valid date-time" in str(app.query_one("#pa-summary", Static).render())
        when.value = "2026-11-26T10:00"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Event(when=dt.datetime(2026, 11, 26, 10, 0))
