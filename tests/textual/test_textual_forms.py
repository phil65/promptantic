import datetime as dt
from decimal import Decimal
from functools import partialmethod
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict, cast

from pydantic import BaseModel, Field, SecretStr, create_model, field_validator
import pytest
from textual.app import App
from textual.events import Paste
from textual.widgets import Button, Collapsible, Input, Select, Static, Switch

from promptantic import PromptanticError
from promptantic.form import target_for
from promptantic.textual import FormApp, FormScreen, FormView, fill_inline
from promptantic.textual.editors import ListEditor, MapEditor, ObjectEditor, TextEditor, UnionEditor


if TYPE_CHECKING:
    from textual.pilot import Pilot


class Cat(BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int = 9


class Dog(BaseModel):
    kind: Literal["dog"] = "dog"
    good: bool = True


class Address(BaseModel):
    street: str
    city: str = "Berlin"


class Order(BaseModel):
    customer: Annotated[str, Field(min_length=1)]
    quantity: Annotated[int, Field(ge=1)] = 1
    express: bool = False
    size: Literal["s", "m", "l"] = "m"
    notes: list[str] = []
    pet: Annotated[Cat | Dog, Field(discriminator="kind")] = Cat()
    ship_to: Address | None = None


def inputs(app: App[Any]) -> list[Input]:
    return list(app.query(Input))


async def test_fill_and_submit_a_model() -> None:
    app = FormApp(target_for(Order))
    async with app.run_test() as pilot:
        customer, quantity, *_ = inputs(app)
        customer.value = "Ada"
        quantity.value = "3"
        app.query_one(Switch).value = True
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Order(customer="Ada", quantity=3, express=True)


async def test_errors_show_at_their_fields() -> None:
    app = FormApp(target_for(Order))
    async with app.run_test() as pilot:
        inputs(app)[1].value = "0"  # quantity, below its minimum
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        shown = [str(w.render()) for w in app.query(".pa-errors") if not w.has_class("-empty")]
        assert app.is_running  # not submitted
        assert any("required" in text.lower() for text in shown)  # customer
        assert any("1" in text for text in shown)  # quantity >= 1
        summary = app.query_one("#pa-summary", Static)
        assert not summary.has_class("-empty")


async def test_union_switches_variant_and_lists_add_rows() -> None:
    app = FormApp(target_for(Order))
    async with app.run_test() as pilot:
        inputs(app)[0].value = "Bob"
        union = app.query_one(UnionEditor)
        union.query_children(Select).first().value = 1  # dog
        await pilot.pause()
        notes = app.query_one(ListEditor)
        await pilot.click(notes.query_children(".pa-add").first())
        await pilot.pause()
        notes.query(Input).last().value = "fragile"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    result = app.return_value
    assert isinstance(result, Order)
    assert isinstance(result.pet, Dog)
    assert result.notes == ["fragile"]


async def test_json_schema_gives_a_dict() -> None:
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "count": {"type": "integer", "default": 2},
            "tags": {"type": "array", "items": {"enum": ["x", "y"]}, "uniqueItems": True},
        },
        "required": ["name"],
    }
    app = FormApp(target_for(schema))
    async with app.run_test() as pilot:
        inputs(app)[0].value = "n"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"name": "n", "count": 2}


async def test_initial_values_and_cancel() -> None:
    app = FormApp(target_for(Order), initial={"customer": "Eve", "size": "l"})
    async with app.run_test() as pilot:
        assert inputs(app)[0].value == "Eve"
        app.action_cancel()
        await pilot.pause()
    assert app.cancelled
    assert app.return_value is None


async def test_quit_key_cancels() -> None:
    """Ctrl+Q (Textual's quit) cancels the form instead of returning ``None`` as a result."""
    app = FormApp(target_for(Order))
    async with app.run_test() as pilot:
        await pilot.press("ctrl+q")
        await pilot.pause()
    assert app.cancelled


async def test_fill_inline_raises_when_the_form_crashes(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(BaseModel):
        name: str = "x"

        @field_validator("name")
        @classmethod
        def _fail(cls, value: str) -> str:
            raise RuntimeError(value)

    async def submit(pilot: Pilot[Any]) -> None:
        await pilot.press("ctrl+s")

    monkeypatch.setattr(
        FormApp, "run_async", partialmethod(FormApp.run_async, headless=True, auto_pilot=submit)
    )
    with pytest.raises(PromptanticError) as error:
        await fill_inline(Broken)
    assert isinstance(error.value.__cause__, RuntimeError)
    assert await fill_inline(Order, initial={"customer": "Ada"}) == Order(customer="Ada")


async def test_form_screen_in_a_host_app() -> None:
    results: list[Any] = []

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(FormScreen(Order, initial={"customer": "Kim"}), results.append)

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, FormScreen)
        screen.query_one(FormView).submit()
        await pilot.pause()
    assert results == [Order(customer="Kim")]


async def test_optional_nested_object_is_switched_on_explicitly() -> None:
    app = FormApp(target_for(Order), initial={"customer": "Lu"})
    async with app.run_test() as pilot:
        app.action_submit()  # address switched off: no street needed
        await pilot.pause()
    assert app.return_value == Order(customer="Lu", ship_to=None)

    app = FormApp(target_for(Order), initial={"customer": "Lu"})
    async with app.run_test() as pilot:
        toggle = app.query(".pa-enabled").first(Switch)
        toggle.value = True
        await pilot.pause()
        inputs(app)[-2].value = "Main St 1"  # street (city follows)
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Order(customer="Lu", ship_to=Address(street="Main St 1"))


async def test_typing_starts_in_the_first_field() -> None:
    app = FormApp(target_for(Order))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("A", "d", "a")
        assert inputs(app)[0].value == "Ada"


async def test_choices_without_default_start_empty() -> None:
    schema = {
        "type": "object",
        "properties": {
            "level": {
                "oneOf": [{"const": "low", "title": "Low"}, {"const": "high", "title": "High"}]
            },
            "maybe": {"type": ["boolean", "null"]},
        },
    }
    app = FormApp(target_for(schema))
    async with app.run_test() as pilot:
        level, maybe = app.query(Select)
        assert level.value is Select.NULL
        assert maybe.value is Select.NULL
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {}


class Either(BaseModel):
    value: str | int = ""
    maybe: int | str | None = 0


async def test_union_starts_at_the_variant_of_the_initial_value() -> None:
    app = FormApp(target_for(Either), initial={"value": 5, "maybe": None})
    async with app.run_test() as pilot:
        value, maybe = app.query(Select)
        assert value.value == 1  # the integer variant, not "5" as text
        assert maybe.value is Select.NULL
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Either(value=5, maybe=None)
    assert type(app.return_value.value) is int


async def test_default_of_a_later_variant_is_kept() -> None:
    class Holder(BaseModel):
        pet: Cat | Address = Address(street="Main")
        tags: list[int] | list[str] = ["a"]

    app = FormApp(target_for(Holder))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Holder()


async def test_default_of_a_variant_with_a_pattern_python_cannot_read() -> None:
    class Name(BaseModel):
        name: Annotated[str, Field(pattern=r"^\p{Lu}")] = "Ada"

    class Holder(BaseModel):
        value: Address | Name = Name()

    app = FormApp(target_for(Holder))
    async with app.run_test() as pilot:
        await pilot.pause()
        name = inputs(app)[-1]
        name.value = "ada"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert app.is_running  # pydantic checks the pattern
        name.value = "Eva"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Holder(value=Name(name="Eva"))


async def test_initial_values_of_a_later_variant_are_kept() -> None:
    # the variant Select posts Changed when it mounts with the dog: that must not
    # replace the dog's editor (and its initial values) with an empty one
    app = FormApp(
        target_for(Order), initial={"customer": "Ada", "pet": {"kind": "dog", "good": False}}
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Order(customer="Ada", pet=Dog(good=False))


class Inventory(BaseModel):
    stock: dict[str, int] = {}
    size: tuple[int, int] = (1, 1)


async def test_map_and_tuple_editors() -> None:
    app = FormApp(target_for(Inventory), initial={"stock": {"a": 1, "b": 2}, "size": [3, 4]})
    async with app.run_test(size=(100, 50)) as pilot:
        stock = app.query_one(MapEditor)
        # remove "a", add "c": 5, and an entry left without a key (ignored)
        await pilot.click(stock.query(".pa-remove").first())
        await pilot.pause()
        for _ in range(2):
            await pilot.click(stock.query_children(".pa-add").first())
            await pilot.pause()
        key, value = stock.query(Input)[2:4]
        key.value, value.value = "c", "5"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Inventory(stock={"b": 2, "c": 5}, size=(3, 4))


class Nullable(BaseModel):
    tags: list[str] | None = None
    scores: dict[str, int] | None = None
    sizes: set[Literal["s", "m"]] | None = None
    pair: tuple[int, int] | None = None


async def test_nullable_lists_and_maps_stay_none() -> None:
    empty = Nullable(tags=[], scores={}, sizes=set(), pair=(1, 2))
    for initial in (Nullable(), empty):
        app = FormApp(target_for(Nullable), initial=initial.model_dump(mode="json"))
        async with app.run_test() as pilot:
            await pilot.pause()
            app.action_submit()
            await pilot.pause()
        assert app.return_value == initial


async def test_half_filled_nullable_tuple_is_an_error() -> None:
    app = FormApp(target_for(Nullable))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one(Switch).value = True
        await pilot.pause()
        inputs(app)[-1].value = "2"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert app.is_running
        inputs(app)[-2].value = "1"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Nullable(pair=(1, 2))


async def test_map_entries_without_a_key_of_their_own_are_errors() -> None:
    app = FormApp(target_for(Inventory), initial={"stock": {"a": 1, "b": 2}})
    async with app.run_test() as pilot:
        await pilot.pause()
        key = inputs(app)[0]
        summary = app.query_one("#pa-summary", Static)
        for text, message in (("", "Enter a key"), ("b", "different key")):
            key.value = text
            await pilot.pause()
            app.action_submit()
            await pilot.pause()
            assert message in str(summary.render())
        key.value = "c"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Inventory(stock={"c": 1, "b": 2})


def _is_visible(app: App[Any], selector: str) -> bool:
    region = app.screen.query_one(selector).region
    rows = (region.y, region.bottom - 1)
    if not all(0 <= y < app.size.height for y in rows):
        return False
    return all(app.screen.get_widget_at(region.x + 1, y)[0].id == selector[1:] for y in rows)


@pytest.mark.parametrize("fields", [2, 5, 20])
@pytest.mark.parametrize("size", [(120, 40), (80, 24), (80, 14)])
async def test_only_the_fields_scroll(fields: int, size: tuple[int, int]) -> None:
    """Title, message and buttons stay on the screen, however small it is."""
    model = create_model("Config", **{f"field{i}": (int, ...) for i in range(fields)})

    async def check(app: App[Any], pilot: Pilot[Any]) -> None:
        assert app.focused is app.screen.query(Input).first()
        cast("Any", app if isinstance(app, FormApp) else app.screen).action_submit()
        await pilot.pause()
        for selector in ("#pa-title", "#pa-summary", "#pa-submit", "#pa-cancel"):
            assert _is_visible(app, selector)
        last = app.screen.query(Input).last()
        last.focus()
        await pilot.pause()
        await pilot.wait_for_scheduled_animations()
        assert app.screen.get_widget_at(last.region.x + 1, last.region.y)[0] is last

    app: App[Any] = App()
    async with app.run_test(size=size) as pilot:
        app.push_screen(FormScreen(model, title="Config"))
        await pilot.pause()
        await pilot.pause()
        await check(app, pilot)
    app = FormApp(target_for(model))
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        await check(app, pilot)


def _shown_errors(widget: Any) -> list[str]:
    return [str(e.render()) for e in widget.query(".pa-errors") if not e.has_class("-empty")]


async def test_list_items_are_numbered_and_errors_hit_the_right_row() -> None:
    class Step(BaseModel):
        cmd: str = Field(min_length=2)
        args: list[str] = []

    class Plan(BaseModel):
        steps: list[Step]

    # Starting items get #1, #2, #3 and validation error lands on item 0 only (not item 2)
    initial = {"steps": [{"cmd": "x"}, {"cmd": "ls"}, {"cmd": "cp"}]}
    app = FormApp(target_for(Plan), initial=initial)
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        steps = list(app.query(ObjectEditor).filter(".pa-entry"))
        assert [s.query_one(Collapsible).title for s in steps] == ["#1", "#2", "#3"]
        assert any("2" in m for m in _shown_errors(steps[0]))
        assert _shown_errors(steps[1]) == []
        assert _shown_errors(steps[2]) == []

        # Removing the first item renumbers remaining items and routes errors to the new #2
        steps[2].query(Input).first().value = "z"
        await pilot.pause()
        await pilot.click(app.query(".pa-remove").first(Button))
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        steps = list(app.query(ObjectEditor).filter(".pa-entry"))
        assert [s.query_one(Collapsible).title for s in steps] == ["#1", "#2"]
        assert _shown_errors(steps[0]) == []
        assert any("2" in m for m in _shown_errors(steps[1]))

    # Adding an item after a nested list with rows does not count nested rows
    app = FormApp(target_for(Plan), initial={"steps": [{"cmd": "ls", "args": ["-l", "-a"]}]})
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        app.query(".pa-add").last(Button).press()
        await pilot.pause()
        steps = list(app.query(ObjectEditor).filter(".pa-entry"))
        assert [s.query_one(Collapsible).title for s in steps] == ["#1", "#2"]


async def test_map_errors_follow_renamed_keys() -> None:
    class Scores(BaseModel):
        scores: dict[str, Annotated[int, Field(ge=10)]]

    app = FormApp(target_for(Scores), initial={"scores": {"a": 15}})
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        key, val = inputs(app)[:2]
        key.value = "renamed"
        val.value = "5"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        entry = app.query_one(MapEditor).query(TextEditor).first()
        assert any("10" in m for m in _shown_errors(entry))


async def test_union_errors_show_at_the_picked_variants_field() -> None:
    class NamedCat(BaseModel):
        name: str
        lives: int

        @field_validator("name")
        @classmethod
        def check(cls, name: str) -> str:
            if name.islower():
                raise ValueError("Start with a capital letter")
            return name

    class NamedDog(BaseModel):
        title: str
        barks: int

    class Owner(BaseModel):
        pet: NamedCat | NamedDog

    app = FormApp(target_for(Owner), initial={"pet": {"name": "tom", "lives": 9}})
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        name_editor = app.query(TextEditor).first()
        assert any("Start with a capital letter" in m for m in _shown_errors(name_editor))
        union_own_errors = str(
            app.query_one(UnionEditor).query_children(".pa-errors").first(Static).render()
        )
        assert "Field required" not in union_own_errors

    # Discriminated union: missing required fields show at each field, not collapsed onto union
    class DiscCat(BaseModel):
        kind: Literal["cat"] = "cat"
        name: str
        lives: int

    class DiscOwner(BaseModel):
        pet: Annotated[DiscCat | Dog, Field(discriminator="kind")]

    app = FormApp(target_for(DiscOwner))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        field_editors = list(app.query(TextEditor))
        assert all("Field required" in _shown_errors(ed) for ed in field_editors)


async def test_submit_keeps_unreadable_fields_marked() -> None:
    class Trip(BaseModel):
        start: dt.date
        end: dt.date

    app = FormApp(target_for(Trip))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        start, end = inputs(app)
        start.value = "2026-01-01"
        end.value = "20260105"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        editors = list(app.query(TextEditor))
        assert _shown_errors(editors[0]) == []
        assert _shown_errors(editors[1]) == ["Not a valid date"]
        assert "Not a valid date" in str(app.query_one("#pa-summary", Static).render())


async def test_clearing_a_defaulted_field_does_not_silently_restore_default() -> None:
    class Item(BaseModel):
        name: str = "bob"
        count: int = 3

    # Clearing a string default submits ""; clearing a number default is an error
    app = FormApp(target_for(Item))
    async with app.run_test() as pilot:
        await pilot.pause()
        name, count = inputs(app)
        name.value = ""
        count.value = ""
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert app.is_running
        assert "required" in str(app.query_one("#pa-summary", Static).render()).lower()
        count.value = "5"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Item(name="", count=5)

    # Editing an instance and clearing name also submits "" instead of restoring "bob"
    app = FormApp(target_for(Item), initial={"name": "alice", "count": 9})
    async with app.run_test() as pilot:
        await pilot.pause()
        inputs(app)[0].value = ""
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Item(name="", count=9)


async def _submit_emptied(target: Any, initial: dict[str, Any] | None) -> Any:
    app = FormApp(target_for(target), initial=initial)
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        for field in inputs(app):
            field.value = ""
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        errors = _shown_errors(app)
    return errors or app.return_value


async def test_emptied_optional_fields_without_a_default_are_left_out() -> None:
    class Options(TypedDict, total=False):
        age: int
        nick: str

    schema = {
        "type": "object",
        "properties": {
            "age": {"type": "integer", "default": 3},
            "mail": {"type": "string", "format": "email"},
            "size": {"type": ["integer", "string"]},
            "extra": {},
        },
    }
    assert await _submit_emptied(Options, {"age": 5, "nick": "bob"}) == {}
    values = {"age": 5, "mail": "a@b.de", "size": 1, "extra": [1]}
    assert await _submit_emptied(schema, values) == {}


async def test_emptied_fields_do_not_get_a_default_back() -> None:
    class Item(BaseModel):
        name: str = Field(default_factory=lambda: "bob")
        count: int = Field(default_factory=lambda: 3)
        size: int | str = 5
        price: Decimal = Decimal("1.50")

    errors = await _submit_emptied(Item, {"name": "alice", "count": 9})
    assert errors == ["A value is required"] * 3


async def test_prefix_items_with_extra_items_in_textual() -> None:
    schema = {
        "type": "object",
        "properties": {
            "cmd": {
                "type": "array",
                "prefixItems": [{"type": "string"}],
                "items": {"type": "integer"},
                "minItems": 3,
            }
        },
        "required": ["cmd"],
    }
    # Starting extra items are preserved and editable, and more can be added
    app = FormApp(target_for(schema), initial={"cmd": ["resize", 80, 24]})
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        lst = app.query_one(ListEditor)
        await pilot.click(lst.query_children(".pa-add").first())
        await pilot.pause()
        lst.query(Input).last().value = "16"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"cmd": ["resize", 80, 24, 16]}

    # Without `items`, extra starting values are kept untouched
    open_schema = {
        "type": "object",
        "properties": {"cmd": {"type": "array", "prefixItems": [{"type": "string"}]}},
    }
    app = FormApp(target_for(open_schema), initial={"cmd": ["resize", 80, 24]})
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"cmd": ["resize", 80, 24]}


async def test_decimal_input_does_not_round_through_float() -> None:
    class Price(BaseModel):
        amount: Decimal

    app = FormApp(target_for(Price))
    async with app.run_test() as pilot:
        await pilot.pause()
        inp = app.query_one(Input)
        inp.value = "12345678901234567890.12"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Price(amount=Decimal("12345678901234567890.12"))
    assert str(app.return_value.amount) == "12345678901234567890.12"


async def test_all_lines_of_a_pasted_text_are_kept() -> None:
    class Note(BaseModel):
        text: str
        key: SecretStr
        number: int
        data: Any

    pasted = {
        "text": "first\r\nsecond\r\rthird\r\n",
        "key": "-----BEGIN KEY-----\nabc\n-----END KEY-----\n",
        "number": "5\n",
        "data": '{\n"a": 1\n}\n',
    }
    app = FormApp(target_for(Note))
    async with app.run_test() as pilot:
        await pilot.pause()
        for field, text in zip(inputs(app), pasted.values(), strict=True):
            field.focus()
            await pilot.pause()
            field.post_message(Paste(text))
            await pilot.pause()
        shown = inputs(app)[0].render_line(0).text
        app.action_submit()
        await pilot.pause()
    assert "first↵second↵↵third" in shown
    note = app.return_value
    assert note.text == "first\nsecond\n\nthird"
    assert note.key.get_secret_value() == "-----BEGIN KEY-----\nabc\n-----END KEY-----"
    assert (note.number, note.data) == (5, {"a": 1})


async def test_optional_parts_start_without_a_value() -> None:
    text = {"type": "string"}
    schema = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean"},
            "kind": {"type": ["boolean", "string"]},
            "list": {"type": "array", "minItems": 1, "items": text},
        },
    }
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        flag, kind = app.query(Select)
        assert [flag.value, kind.value] == [Select.NULL, Select.NULL]
        form = app.query(ObjectEditor).first()
        await pilot.click(app.query_one(ListEditor).query_children(".pa-add").first())
        await pilot.pause()
        app.query(Input).last().value = "a"
        flag.value = False
        kind.value = 0
        await pilot.pause()
        assert form.get_value() == {"flag": False, "kind": False, "list": ["a"]}
        await pilot.click(app.query_one(ListEditor).query(".pa-remove").first())
        flag.value = Select.NULL
        kind.value = Select.NULL
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {}


async def test_emptied_list_does_not_get_its_default_back() -> None:
    class Item(BaseModel):
        tags: Annotated[list[str], Field(min_length=1)] = ["a"]

    app = FormApp(target_for(Item))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        await pilot.click(app.query_one(ListEditor).query(".pa-remove").first())
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
        assert app.is_running
        assert _shown_errors(app)


async def test_keys_have_to_match_the_patterns() -> None:
    patterns = {"^S_": {"type": "string"}, "^I_": {"type": "integer"}}
    schema = {"type": "object", "patternProperties": patterns, "additionalProperties": False}
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        await pilot.click(app.query_one(MapEditor).query_children(".pa-add").first())
        await pilot.pause()
        app.query_one(Select).value = 1  # the kind of value: the key isn't known yet
        await pilot.pause()
        key, value = inputs(app)
        key.value, value.value = "a", "5"
        app.action_submit()
        await pilot.pause()
        assert _shown_errors(app) == ["The key must match ^S_ or ^I_"]
        key.value = "I_a"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"I_a": 5}


async def test_values_of_a_default_factory_can_be_removed() -> None:
    class Item(BaseModel):
        tags: list[str] = Field(default_factory=lambda: ["a"])
        note: str | None = Field(default_factory=lambda: "n")

    app = FormApp(target_for(Item))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        assert [i.value for i in inputs(app)] == ["a", "n"]
        await pilot.click(app.query_one(ListEditor).query(".pa-remove").first())
        await pilot.pause()
        inputs(app)[-1].value = ""
        app.action_submit()
        await pilot.pause()
    assert app.return_value == Item(tags=[], note=None)


async def test_a_default_does_not_keep_the_key_from_choosing_the_editor() -> None:
    patterns = {
        "^A_": {"const": "fixed"},
        "^I_": {"type": "integer", "default": 1},
        "^S_": {"type": "string"},
    }
    schema = {"type": "object", "patternProperties": patterns, "additionalProperties": False}
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        await pilot.click(app.query_one(MapEditor).query_children(".pa-add").first())
        await pilot.pause()
        for name in ("A_1", "I_1", "A_1", "I_1"):  # nothing is entered: it follows the key
            inputs(app)[0].value = name
            await pilot.pause()
            assert [box.value for box in inputs(app)[1:]] == ([] if name == "A_1" else ["1"])
        inputs(app)[1].value = "5"
        await pilot.pause()
        inputs(app)[0].value = "S_1"  # what was entered isn't lost
        await pilot.pause()
        assert inputs(app)[1].value == "5"
        inputs(app)[0].value = "I_2"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"I_2": 5}


async def test_the_key_of_a_new_entry_says_what_its_value_is() -> None:
    schema = {"type": "object", "patternProperties": {"^I_": {"type": "integer"}, "^B_": False}}
    app = FormApp(target_for(schema))
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        for name, text, kind in (("I_a", "5", "integer"), ("other", '"x"', "text")):
            await pilot.click(app.query_one(MapEditor).query_children(".pa-add").first())
            await pilot.pause()
            inputs(app)[-2].focus()
            await pilot.press(*name)
            await pilot.pause()
            assert app.focused is inputs(app)[-2]
            value = inputs(app)[-1]
            assert value.type == kind
            value.value = text
            await pilot.pause()
        inputs(app)[-2].value = "I_b"  # the value that's there isn't lost
        await pilot.pause()
        assert inputs(app)[-1].value == '"x"'
        inputs(app)[-2].value = "other"
        await pilot.pause()
        app.action_submit()
        await pilot.pause()
    assert app.return_value == {"I_a": 5, "other": "x"}
