import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    create_model,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel
import pytest

from promptantic import fill
from promptantic.sequential import fill_sequential


class Address(BaseModel):
    street: str
    city: str = "Berlin"


class Order(BaseModel):
    customer: Annotated[str, Field(min_length=1)]
    quantity: Annotated[int, Field(ge=1)] = 1
    express: bool = False
    size: Literal["s", "m", "l"] = "m"
    notes: list[str] = []
    ship_to: Address | None = None


async def run(target, keys: str, **kwargs):
    lines: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        result = await asyncio.wait_for(
            fill_sequential(target, session=session, echo=lines.append, **kwargs), timeout=10
        )
    return result, lines


async def test_fields_in_turn() -> None:
    # customer, quantity, express, size (3 = l), add a note? y, note, another? n, fill address? y,
    # street, city (keep default)
    keys = "Ada\n3\ny\n3\ny\nfragile\nn\ny\nMain St 1\n\n"
    result, lines = await run(Order, keys)
    assert result == Order(
        customer="Ada",
        quantity=3,
        express=True,
        size="l",
        notes=["fragile"],
        ship_to=Address(street="Main St 1"),
    )
    assert "  3) l" in lines


async def test_defaults_and_initial_values() -> None:
    # every prompt accepts its default; the optional address is skipped
    result, _ = await run(Order, "\n\n\n\nn\nn\n", initial={"customer": "Eve"})
    assert result == Order(customer="Eve")


async def test_invalid_input_is_asked_again() -> None:
    # quantity "0" is rejected while typing (minimum 1), then "2" is accepted
    result, _ = await run(Order, "Kim\n0\n2\n\n\nn\nn\n")
    assert result.quantity == 2  # noqa: PLR2004


async def test_other_digits_are_no_choice() -> None:
    schema = {
        "type": "object",
        "properties": {
            "size": {"enum": ["s", "m"]},
            "tags": {"type": "array", "items": {"enum": ["x", "y"]}, "uniqueItems": True},
        },
    }
    # "²" is a digit for str.isdigit() but not for int(): rejected, then corrected
    result, _ = await run(schema, "²\n\x7f2\n1,²\n\x7f2\n")
    assert result == {"size": "m", "tags": ["x", "y"]}


async def test_json_schema_gives_a_dict() -> None:
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "tags": {"type": "array", "items": {"enum": ["x", "y", "z"]}, "uniqueItems": True},
            "size": {"type": ["integer", "string"]},
        },
        "required": ["name"],
    }
    result, _ = await run(schema, "n\n1,3\n2\nbig\n")
    assert result == {"name": "n", "tags": ["x", "z"], "size": "big"}


async def test_fill_picks_sequential_without_a_terminal(monkeypatch) -> None:
    calls: list[str] = []

    async def fake(target, **kwargs):
        calls.append("sequential")
        return {"ok": True}

    monkeypatch.setattr("promptantic.sequential.fill_sequential", fake)
    assert await fill({"type": "object"}) == {"ok": True}  # pytest's stdin isn't a TTY
    assert calls == ["sequential"]


async def test_fill_picks_textual_in_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    calls: list[tuple[str, Any]] = []

    async def fake(target: Any, **kwargs: Any) -> Any:
        calls.append(("textual", kwargs))
        return {"ok": True}

    monkeypatch.setattr("promptantic.textual.fill_inline", fake)
    monkeypatch.setattr("promptantic.api._textual_usable", lambda: True)
    assert await fill({"type": "object"}, title="T") == {"ok": True}
    assert await fill({"type": "object"}, ui="textual", initial={"a": 1}) == {"ok": True}
    assert calls == [
        ("textual", {"title": "T", "initial": None}),
        ("textual", {"title": None, "initial": {"a": 1}}),
    ]


def test_textual_unusable_when_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    from promptantic import api

    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    assert not api._textual_usable()


@pytest.mark.parametrize("redirected", [None, "stdin", "stdout", "__stderr__"])
def test_textual_needs_all_streams(monkeypatch: pytest.MonkeyPatch, redirected: str | None) -> None:
    from promptantic import api

    class Stream:
        def __init__(self, terminal: bool) -> None:
            self.isatty = lambda: terminal

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    streams = {name: Stream(name != redirected) for name in ("stdin", "stdout", "__stderr__")}
    fake = SimpleNamespace(**streams)
    monkeypatch.setattr(api, "sys", fake)
    assert api._textual_usable() == (redirected is None)


async def test_end_of_input_cancels() -> None:
    from promptantic import FormCancelledError

    with create_pipe_input() as pipe:
        pipe.send_text("Ada\n")
        pipe.close()
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        with pytest.raises(FormCancelledError):
            await asyncio.wait_for(fill_sequential(Order, session=session, echo=print), 10)


class Credentials(BaseModel):
    user: str
    token: SecretStr


class Service(BaseModel):
    name: str
    creds: Credentials
    keys: list[SecretStr] = []


async def test_editing_an_instance_keeps_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    from promptantic import ModelGenerator

    instance = Service(
        name="api",
        creds=Credentials(user="ada", token=SecretStr("real-secret")),
        keys=[SecretStr("k1")],
    )
    seen: list[Any] = []

    async def sequential_fill(target: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["initial"])
        # accept every default: name, user, token, keep k1, add a key? n
        result, lines = await run(target, "\n\n\n\nn\n", initial=kwargs["initial"])
        seen.append(lines)
        return result

    monkeypatch.setattr("promptantic.generator.fill", sequential_fill)
    result = await ModelGenerator().apopulate(instance)
    assert result.creds.token.get_secret_value() == "real-secret"
    assert [k.get_secret_value() for k in result.keys] == ["k1"]
    assert "real-secret" not in str(seen[1])  # never echoed


async def test_secret_default_is_shown_masked() -> None:
    lines: list[str] = []
    prompts: list[str] = []
    with create_pipe_input() as pipe:
        pipe.send_text("\n\n")
        session: PromptSession[str] = PromptSession(input=pipe, output=DummyOutput())
        original = session.prompt_async

        async def prompt_async(message: Any, **kwargs: Any) -> str:
            prompts.append(str(message))
            return await original(message, **kwargs)

        session.prompt_async = prompt_async  # ty: ignore[invalid-assignment]
        result = await asyncio.wait_for(
            fill_sequential(
                Credentials,
                session=session,
                echo=lines.append,
                initial={"user": "ada", "token": "real-secret"},
            ),
            timeout=10,
        )
    assert result.token.get_secret_value() == "real-secret"
    assert any("[********]" in p for p in prompts)
    assert not any("real-secret" in p for p in prompts)


class ApiConfig(BaseModel):
    token: SecretStr = SecretStr("default-token")
    keys: list[SecretStr] = [SecretStr("k1")]


async def test_secret_field_default_is_kept() -> None:
    """Accepting a secret's declared default keeps it (pydantic's schema masks it)."""
    # token: keep the default; keys[0]: keep; add another key? n
    result, lines = await run(ApiConfig, "\n\nn\n")
    assert result.token.get_secret_value() == "default-token"
    assert [k.get_secret_value() for k in result.keys] == ["k1"]
    assert not any("default-token" in line for line in lines)


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str


async def test_initial_extra_keys_are_kept() -> None:
    result, _ = await run(Loose, "\n", initial={"name": "a", "color": "red"})
    assert result.model_dump() == {"name": "a", "color": "red"}


async def test_initial_extra_keys_dropped_when_not_allowed() -> None:
    result, _ = await run(Address, "\n\n", initial={"street": "s", "bogus": 1})
    assert result == Address(street="s")


class Aliased(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    user_name: str
    max_items: int = Field(3, alias="limit")
    home: Address | None = None


async def test_editing_an_instance_keeps_aliased_values() -> None:
    from promptantic.generator import initial_values

    instance = Aliased(user_name="bob", limit=7, home=Address(street="Main"))
    # the form's properties are the aliases: keep every starting value (Enter), the
    # optional address is filled in (default yes), street and city kept
    result, _ = await run(Aliased, "\n\n\n\n\n", initial=initial_values(instance))
    assert result == instance


class Scores(BaseModel):
    scores: dict[str, int] = {}
    choice: int | str | None = None


async def test_map_keeps_entries_and_adds_new_ones() -> None:
    # scores.a [1]: keep; add an entry? y; key b; value 2; another? n; choice: none (empty)
    result, lines = await run(Scores, "\ny\nb\n2\nn\n\n", initial={"scores": {"a": 1}})
    assert result == Scores(scores={"a": 1, "b": 2})
    assert "  1) integer" in lines


async def test_map_key_must_not_be_empty() -> None:
    # add an entry? y; empty key is asked again; key k; value 1; another? n; choice 2 (str), "x"
    result, _ = await run(Scores, "y\n\nk\n1\nn\n2\nx\n")
    assert result == Scores(scores={"k": 1}, choice="x")


class Nullable(BaseModel):
    tags: list[str] | None = None
    scores: dict[str, int] | None = None
    sizes: set[Literal["s", "m"]] | None = None
    pair: tuple[int, int] | None = None


async def test_nullable_lists_and_maps_stay_none() -> None:
    # tags: none; scores: none; sizes: none; fill in pair? n
    result, _ = await run(Nullable, "\n\n\n\n")
    assert result == Nullable()
    empty = Nullable(tags=[], scores={}, sizes=set(), pair=(1, 2))
    result, _ = await run(Nullable, "\n" * 6, initial=empty.model_dump(mode="json"))
    assert result == empty
    # a pair can be entered, and be taken away again
    result, _ = await run(Nullable, "\n\n\ny\n3\n4\n")
    assert result == Nullable(pair=(3, 4))
    result, _ = await run(Nullable, "\n\n\nn\n", initial=result.model_dump(mode="json"))
    assert result == Nullable()


async def test_nullable_list_with_a_minimum_length_stays_none() -> None:
    class Filled(BaseModel):
        tags: Annotated[list[str], Field(min_length=1)] | None = None

    result, _ = await run(Filled, "\n")
    assert result == Filled()
    result, _ = await run(Filled, "y\na\n\n")
    assert result == Filled(tags=["a"])
    result, _ = await run(Filled, "\n\n\n", initial={"tags": ["a"]})
    assert result == Filled(tags=["a"])
    result, _ = await run(Filled, "n\n", initial={"tags": ["a"]})
    assert result == Filled()


class Either(BaseModel):
    value: str | int = ""
    maybe: int | str | None = None


async def test_union_starts_at_the_variant_of_the_starting_value() -> None:
    # value 5 is the integer variant (2): Enter keeps the pick and the 5; maybe is None:
    # Enter leaves it empty instead of picking the first variant
    result, _ = await run(Either, "\n\n\n", initial={"value": 5, "maybe": None})
    assert result == Either(value=5, maybe=None)
    assert type(result.value) is int  # not "5"


async def test_union_other_variant_starts_empty() -> None:
    # value 5, switch to the string variant (1): its prompt has no default, type "x"
    result, _ = await run(Either, "1\nx\n\n", initial={"value": 5})
    assert result == Either(value="x")


class Names(BaseModel):
    names: dict[int, str]


class Tags(BaseModel):
    tags: list[str]

    @field_validator("tags")
    @classmethod
    def check(cls, tags: list[str]) -> list[str]:
        if len(set(tags)) < len(tags):
            raise ValueError("a tag is given twice")
        return tags


async def test_a_map_entry_with_a_wrong_key_can_be_removed() -> None:
    first = "y\n1o\nten\ny\n7\nseven\nn\n"
    # remove entries? y, keep "1o"? n, keep 7? (Enter), its value, add another one
    second = "y\nn\n\n\ny\n10\nten\nn\n"
    result, lines = await run(Names, first + second)
    assert result == Names(names={7: "seven", 10: "ten"})
    assert "Please fix:" in lines


async def test_a_list_entry_can_be_removed() -> None:
    first = "y\na\ny\na\ny\nb\nn\n"
    # nothing to remove (Enter): the values are asked again, and still wrong
    second = "\n\n\n\nn\n"
    third = "y\n\nn\n\n\n\nn\n"
    result, lines = await run(Tags, first + second + third)
    assert result == Tags(tags=["a", "b"])
    assert lines.count("Please fix:") == 2  # noqa: PLR2004


async def test_choices_that_differ_in_case_only() -> None:
    class Prefix(BaseModel):
        unit: Literal["m", "M", "kilo"]

    for typed, picked in (("M", "M"), ("m", "m"), ("2", "M"), ("KILO", "kilo")):
        result, _ = await run(Prefix, f"{typed}\n")
        assert result.unit == picked

    class Ambiguous(BaseModel):
        unit: Literal["Mm", "MM"]

    result, _ = await run(Ambiguous, "mm\n\x15MM\n")  # neither of them: asked again
    assert result.unit == "MM"


@pytest.mark.parametrize(
    ("kind", "question"),
    [
        (str, "Keep Names *.1o (ten)"),
        (SecretStr, "Keep Names *.1o"),
        (SecretStr | int, "Keep Names *.1o"),
    ],
)
async def test_the_question_about_an_entry_does_not_show_secrets(kind: Any, question: str) -> None:
    model = create_model("Model", names=(dict[int, kind], ...))
    questions: list[str] = []

    class Session(PromptSession[str]):
        async def prompt_async(self, message: Any = None, **kwargs: Any) -> str:  # type: ignore[override]
            questions.append(message)
            return await super().prompt_async(message, **kwargs)

    variant = "" if kind in (str, SecretStr) else "1\n"
    keys = f"y\n1o\n{variant}ten\nn\n" + "y\nn\nn\n"  # remove entries, but not to keep "1o"
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session = Session(input=pipe, output=DummyOutput())
        form = fill_sequential(model, session=session, echo=lambda _: None)
        result = await asyncio.wait_for(form, timeout=10)
    assert result.model_dump() == {"names": {}}
    assert f"{question}? [Y/n]: " in questions


async def test_prefix_items_with_extra_items() -> None:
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
    # Starting value accepted unchanged
    result, _ = await run(schema, "\n\n\nn\n", initial={"cmd": ["resize", 80, 24]})
    assert result == {"cmd": ["resize", 80, 24]}
    # Entering from scratch meets minItems=3 and allows adding one more
    result, _ = await run(schema, "move\n10\n20\ny\n30\nn\n")
    assert result == {"cmd": ["move", 10, 20, 30]}

    # Without `items`, extra starting values are kept
    open_schema = {
        "type": "object",
        "properties": {"cmd": {"type": "array", "prefixItems": [{"type": "string"}]}},
    }
    result, _ = await run(open_schema, "\n", initial={"cmd": ["resize", 80, 24]})
    assert result == {"cmd": ["resize", 80, 24]}
    # ... but asked for if minItems needs them (fill in the optional tuple? y)
    open_schema["properties"]["cmd"]["minItems"] = 2
    result, _ = await run(open_schema, 'y\nmove\n{"x": 1}\nn\n')
    assert result == {"cmd": ["move", {"x": 1}]}


async def test_decimal_is_asked_as_one_exact_field() -> None:
    class Price(BaseModel):
        amount: Decimal

    # No union prompt; "1.1000" and high precision are preserved without float rounding
    result, _ = await run(Price, "12345678901234567890.12\n")
    assert result == Price(amount=Decimal("12345678901234567890.12"))
    assert str(result.amount) == "12345678901234567890.12"
    result, _ = await run(Price, "1.1000\n")
    assert str(result.amount) == "1.1000"


async def test_text_at_a_yes_no_question_is_not_a_no() -> None:
    class Contact(BaseModel):
        tags: list[str] = []
        address: Address | None = None

    # the prompt keeps the text and shows an error: it's replaced (Ctrl-U) by an answer
    keys = "red\n\x15y\nred\nn\nRome\n\x15yes\nMain St 1\nRome\n"
    result, _ = await run(Contact, keys)
    assert result == Contact(tags=["red"], address=Address(street="Main St 1", city="Rome"))
    # a typo doesn't remove what is there
    result, _ = await run(Contact, "\n\nyep\n\x15\n\n\n", initial=result.model_dump())
    assert result.address == Address(street="Main St 1", city="Rome")


async def test_validators_do_not_change_what_was_entered() -> None:
    class Price(BaseModel):
        cents: int
        quantity: int

        @model_validator(mode="before")
        @classmethod
        def _from_euros(cls, data: Any) -> Any:
            data["cents"] *= 100
            return data

        @field_validator("quantity")
        @classmethod
        def _some(cls, value: int) -> int:
            if value < 1:
                raise ValueError("at least 1")
            return value

    # the first round fails, the second one starts with 5 again
    result, lines = await run(Price, "5\n0\n\n2\n")
    assert "Please fix:" in lines
    assert result == Price.model_construct(cents=500, quantity=2)


async def test_a_nullable_union_without_a_value_can_stay_empty() -> None:
    class Cat(BaseModel):
        name: str

    class Dog(BaseModel):
        breed: str

    class Owner(BaseModel):
        pet: Cat | Dog | None
        code: int | str | None

    result, _ = await run(Owner, "\n\n")
    assert result == Owner(pet=None, code=None)
    result, _ = await run(Owner, "2\nPug\n1\n7\n")
    assert result == Owner(pet=Dog(breed="Pug"), code=7)
    result, _ = await run(Owner, "\n\n\n\n", initial=result)  # a value is kept
    assert result == Owner(pet=Dog(breed="Pug"), code=7)
    # a property of a JSON Schema that isn't required
    schema = {"type": "object", "properties": {"id": {"type": ["integer", "string"]}}}
    assert (await run(schema, "\n"))[0] == {}


async def test_a_key_entered_twice_is_edited() -> None:
    schema = {"type": "object", "additionalProperties": {"type": "integer"}}
    result, lines = await run(schema, "y\na\n1\ny\na\n\ny\nb\n2\nn\n")
    assert result == {"a": 1, "b": 2}  # Enter keeps the first value
    assert "  a is already there, this changes it" in lines
    assert (await run(schema, "y\na\n1\ny\na\n3\nn\n"))[0] == {"a": 3}


async def test_keys_have_to_match_the_patterns() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^S_": {"type": "string"}},
        "additionalProperties": False,
        "minProperties": 1,
    }
    # "a" is rejected while typing, then corrected
    result, _ = await run(schema, "y\na\n\x7fS_a\nx\nn\n")
    assert result == {"S_a": "x"}


async def test_optional_parts_are_filled_in_when_asked_for() -> None:
    integer = {"type": "integer"}
    schema = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean"},
            "list": {"type": "array", "minItems": 1, "items": integer},
            "pair": {"type": "array", "prefixItems": [integer, integer]},
        },
    }
    # flag n; fill in the list? y, 1, add an item? n; fill in the pair? y, 2, 3
    result, _ = await run(schema, "n\ny\n1\nn\ny\n2\n3\n")
    assert result == {"flag": False, "list": [1], "pair": [2, 3]}
    required, _ = await run({**schema, "required": list(schema["properties"])}, "n\n1\nn\n2\n3\n")
    assert required == result


async def test_optional_values_are_not_replaced_by_a_default() -> None:
    class Item(BaseModel):
        tags: Annotated[set[Literal["a", "b"]], Field(min_length=1)] = {"a"}

    # "," picks nothing: an error, not the default. Then "2"
    result, lines = await run(Item, ",\n2\n")
    assert result == Item(tags={"b"})
    assert "Please fix:" in lines


async def test_a_picked_variant_is_filled_in() -> None:
    street = {"type": "object", "properties": {"street": {"type": "string"}}}
    kinds: list[dict[str, Any]] = [
        {"type": "boolean"},
        {**street, "required": ["street"]},
        {"type": "array", "minItems": 1, "items": {"type": "integer"}},
        {"type": "string"},
    ]
    for schema in ({"anyOf": kinds}, {"anyOf": [*kinds, {"type": "null"}]}):
        form = {"type": "object", "properties": {"x": schema}}
        # Enter is no answer for the boolean; the others don't ask "Fill in X?" again
        assert (await run(form, "1\n\ny\n"))[0] == {"x": True}
        assert (await run(form, "2\nMain\n"))[0] == {"x": {"street": "Main"}}
        assert (await run(form, "3\n5\nn\n"))[0] == {"x": [5]}
        assert (await run(form, "4\n\n"))[0] == {}


class Emptied(BaseModel):
    text: str | None = "x"
    number: int | None = 5
    flag: bool | None = True
    size: Literal["s", "-"] | None = "s"
    picks: set[Literal["a", "b"]] | None = {"a"}
    kind: int | str | None = 3
    secret: SecretStr | None = SecretStr("abc")


async def test_a_dash_enters_null() -> None:
    result, _ = await run(Emptied, "-\n" * 7)
    assert result == Emptied(**dict.fromkeys(Emptied.model_fields))
    # Enter keeps the values; a kind is picked, and its value asked for
    assert (await run(Emptied, "\n" * 8))[0] == Emptied()
    result, _ = await run(Emptied, "\\-\n" + "\n" * 2 + "\\-\n" + "\n" * 4)
    assert result == Emptied(text="-", size="-")


async def test_a_dash_is_text_where_there_is_no_null() -> None:
    class Item(BaseModel):
        needed: str = "x"
        empty: str | None = None
        dash: str | None = "-"
        more: str | None = "x"
        blank: str | None = ""

    # Enter keeps the dash
    result, _ = await run(Item, "-\n-\n\n\\\\-\n-\n")
    assert result == Item(needed="-", empty="-", dash="-", more="\\-", blank=None)


async def test_the_dash_is_offered_only_for_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    prompt_async = PromptSession.prompt_async

    async def spy(self: Any, message: str, **kwargs: Any) -> str:
        messages.append(message)
        return await prompt_async(self, message, **kwargs)

    monkeypatch.setattr(PromptSession, "prompt_async", spy)

    class Item(BaseModel):
        needed: str = "x"
        empty: str | None = None
        note: str | None = "x"
        secret: SecretStr | None = SecretStr("abc")

    await run(Item, "\n" * 4)
    assert messages == [
        "Needed [x]: ",
        "Empty: ",
        "Note [x] (- for none): ",
        "Secret [********] (- for none): ",
    ]
