from functools import partialmethod
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import BaseModel, Field, create_model, field_validator
import pytest
from textual.app import App
from textual.widgets import Input, Select, Static, Switch

from promptantic import PromptanticError
from promptantic.form import target_for
from promptantic.textual import FormApp, FormScreen, FormView, fill_inline
from promptantic.textual.editors import ListEditor, MapEditor, UnionEditor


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
    assert app.return_value == {"name": "n", "count": 2, "tags": []}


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
    assert app.return_value == {"maybe": None}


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
