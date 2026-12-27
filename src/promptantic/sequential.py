r"""Ask for a form one field at a time (prompt-toolkit), where a full TUI can't run.

Walks the same form tree as the Textual renderer: each field is a prompt that
checks its input as it's typed (the field's own constraints), choices and union
variants are numbered lists, lists and maps ask whether to add another entry,
and optional objects (or tuples, or lists that can't be empty) ask whether to fill
them in at all. After the last field the whole value is validated; on problems they're
listed and the form is asked again, with everything entered so far as the defaults.

Enter keeps the value a field has. If it can be ``null``, too, ``-`` removes the value, and
a backslash before it (``\-``) enters the text ``-``.
"""

from contextlib import contextmanager
import re
from typing import TYPE_CHECKING, Any

from prompt_toolkit import PromptSession
from prompt_toolkit.clipboard import InMemoryClipboard
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.validation import ValidationError as PromptValidationError, Validator

from promptantic.form import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    ChoiceNode,
    FieldError,
    FormCancelledError,
    FormTarget,
    FormValidationError,
    NullNode,
    NumberNode,
    ObjectNode,
    SchemaError,
    StringNode,
    TupleNode,
    UnionNode,
    build_form,
    can_be_left_out,
    choice_index,
    empty_collection,
    field_errors,
    format_text,
    key_error,
    no_value,
    plain_text,
    target_for,
    text_value,
    variant_index,
    variant_needs_value,
)
from promptantic.form.picked import default_picks, picks_inside


if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from prompt_toolkit.document import Document

    from promptantic.form import FormNode, Path, Picked
    from promptantic.form.nodes import Unset


_MAX_UNASKED = 10_000
"""Parts of a value that are filled in without a question (``const``, ``null``) in a row."""

_YES = ("y", "yes", "j", "ja", "true", "1")
_NO = ("n", "no", "nein", "false", "0")


async def fill_sequential(
    target: FormTarget[Any] | type[Any] | Mapping[str, Any],
    *,
    title: str | None = None,
    initial: Any = None,
    session: PromptSession[str] | None = None,
    echo: Callable[[str], None] = print,
) -> Any:
    """Ask for every field in turn and return the validated result.

    Raises:
        FormCancelledError: The user pressed Ctrl-C or Ctrl-D.
        FormValidationError: The value isn't valid, and there was nothing to ask for.
        SchemaError: The schema isn't usable, or only fits values without end.
    """
    form_target = target if isinstance(target, FormTarget) else target_for(target)

    def say(text: str) -> None:
        echo(plain_text(text))

    asker = _Asker(session or PromptSession(), say, python_patterns=form_target.python_patterns)
    root = build_form(form_target.form_schema())
    if heading := title or form_target.title:
        say(heading)
    value, picks = form_target.start(initial)
    asker.start_with(picks)
    while True:
        asker.start_round()
        try:
            value = await asker.ask(root, "", value, required=True, depth=0)
        except EOFError, KeyboardInterrupt:  # Ctrl-D / Ctrl-C
            raise FormCancelledError from None
        except RecursionError:  # e.g. a required field with the object itself
            raise SchemaError("The form contains itself, there's no end to it") from None
        try:
            return form_target.validate({} if value is UNSET else value, asker.picked)
        except FormValidationError as exc:
            if not asker.asked:  # e.g. only constants: another round would be the same
                raise
            say("Please fix:")
            for issue in exc.issues:
                where = ".".join(map(str, issue.path)) or "value"
                say(f"  {where}: {issue.message}")


class _Asker:
    def __init__(
        self, session: PromptSession[str], echo: Callable[[str], None], *, python_patterns: bool
    ) -> None:
        self.session = session
        self.rounds = 0
        """How often the form was asked: after an error, entries can be removed, too."""
        self.echo = echo
        self.python_patterns = python_patterns
        self.asked = False
        self._unasked = 0
        self._path: Path = ()
        """Where in the value the current question is."""
        self._shown: dict[Path, tuple[int, ...]] = {}
        """The variants of unions, in this round."""
        self._explicit: set[Path] = set()
        """Which of them the user picked: the others are guesses from a starting value."""
        self._before: dict[Path, tuple[int, ...]] = {}
        """The picked ones of the round before, and those of the starting values."""

    @property
    def picked(self) -> dict[Path, tuple[int, ...]]:
        """The variants picked in this round, and those kept from instances."""
        return {path: self._shown[path] for path in self._explicit}

    def start_with(self, picks: Picked) -> None:
        """The variants of unions in the starting value."""
        self._shown, self._explicit = dict(picks), set(picks)

    def start_round(self) -> None:
        self.rounds += 1
        self._before, self._shown, self._explicit = self.picked, {}, set()

    def _start_with_default(self, node: FormNode) -> None:
        """The current value is the node's default: what was picked before doesn't count."""
        count = len(self._path)
        self._before = {p: i for p, i in self._before.items() if p[:count] != self._path}
        outer = self._shown.get(self._path, ())  # this node is a variant itself
        for path, indexes in default_picks(node).items():
            self._before[*self._path, *path] = indexes if path else (*outer, *indexes)

    def _keep(self, key: str) -> None:
        """A part of the current value stays as it is, without a question."""
        kept = picks_inside(self._before, (*self._path, key))
        picks = {(*self._path, key, *path): indexes for path, indexes in kept.items()}
        self._shown |= picks
        self._explicit |= picks.keys()

    @contextmanager
    def _at(self, key: str | int) -> Generator[None]:
        """Ask for a part of the current value."""
        outer = self._path
        self._path = (*outer, key)
        # a map key that is entered again: its value is the starting value now
        inside = [path for path in self._shown if path[: len(self._path)] == self._path]
        self._before = {
            **self._before,
            **{p: self._shown[p] for p in inside if p in self._explicit},
        }
        for path in inside:
            del self._shown[path]
            self._explicit.discard(path)
        try:
            yield
        finally:
            self._path = outer

    async def ask(  # noqa: PLR0911
        self, node: FormNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> Any | Unset:
        self._unasked += 1
        if self._unasked > _MAX_UNASKED:  # e.g. `items: {const: 1}, minItems: 1e9`
            raise SchemaError("The form has too many parts that aren't asked for")
        if initial is UNSET:
            initial = node.meta.default
            self._start_with_default(node)
        match node:
            case StringNode() | NumberNode() | AnyNode():
                return await self._text(node, label, initial, required=required)
            case BooleanNode():
                return await self._boolean(node, label, initial, required=required)
            case ChoiceNode():
                return await self._choice(node, label, initial, required=required)
            case NullNode():
                return UNSET if _starts_left_out(initial, required=required) else None
            case ArrayNode() if node.multi_choice:
                return await self._multi_choice(node, label, initial, required=required)
            case ArrayNode():
                return await self._array(node, label, initial, required=required, depth=depth)
            case TupleNode():
                return await self._tuple(node, label, initial, required=required, depth=depth)
            case ObjectNode() if node.is_map:
                return await self._map(node, label, initial, required=required, depth=depth)
            case ObjectNode():
                return await self._object(node, label, initial, required=required, depth=depth)
            case UnionNode():
                return await self._union(node, label, initial, required=required, depth=depth)

    async def _prompt(
        self,
        message: str,
        *,
        default: str = "",
        validator: Callable[[str], object] | None = None,
        secret: bool = False,
    ) -> str:
        """Ask once; empty input means ``default`` (shown in brackets, not pre-filled).

        A secret's default is shown masked.
        """

        def check(text: str) -> None:
            if validator is not None:
                validator(text or default)

        message += _shown(default, secret=secret)
        return await self._input(message, validator=check, secret=secret) or default

    async def _prompt_or_null(
        self,
        node: FormNode,
        initial: Any,
        message: str,
        *,
        default: str = "",
        validator: Callable[[str], object],
        secret: bool = False,
    ) -> str | None:
        """Like :meth:`_prompt`; ``None``: the user entered ``null`` in place of a value."""
        if not node.nullable or initial is UNSET or initial is None:
            return await self._prompt(message, default=default, validator=validator, secret=secret)

        def read(text: str) -> str | None:
            if text == "-":
                return None
            return (text[1:] if _ESCAPED.fullmatch(text) else text) or default

        def check(text: str) -> None:
            answer = read(text)
            if answer is not None:
                validator(answer)

        message += f"{_shown(default, secret=secret)} (- for none)"
        return read(await self._input(message, validator=check, secret=secret))

    async def _input(
        self, message: str, *, validator: Callable[[str], object], secret: bool = False
    ) -> str:
        self.asked = True
        self._unasked = 0

        # the history keeps every input, and offers it at the next prompts: not for a secret
        buffer = self.session.default_buffer
        history = buffer.history
        if secret:
            buffer.history = DummyHistory()
        try:
            return await self.session.prompt_async(
                f"{message}: ",
                validator=_validator(validator),
                is_password=secret,
                validate_while_typing=False,
            )
        finally:
            buffer.history = history

    async def _text(
        self, node: StringNode | NumberNode | AnyNode, label: str, initial: Any, *, required: bool
    ) -> Any | Unset:
        if node.meta.description:
            self.echo(f"  ({node.meta.description})")
        allow_empty = not required or node.nullable
        default = format_text(node, initial)

        def parse(text: str) -> Any | Unset:
            return text_value(
                node,
                text,
                initial,
                optional=_starts_left_out(initial, required=required),
                can_leave_out=can_be_left_out(node, required=required),
            )

        def check(text: str) -> None:
            value = parse(text)
            if value is UNSET:
                if not allow_empty:
                    raise FieldError("A value is required")
                return
            if errors := field_errors(node, value, python_patterns=self.python_patterns):
                raise FieldError("; ".join(errors))

        secret = node.meta.write_only or (isinstance(node, StringNode) and node.secret)
        app = self.session.app
        clipboard = app.clipboard  # what ctrl+u cuts can be pasted at the next prompts
        if secret:
            app.clipboard = InMemoryClipboard()
        try:
            text = await self._prompt_or_null(
                node, initial, label, default=default, validator=check, secret=secret
            )
        finally:
            app.clipboard = clipboard
        return None if text is None else parse(text)

    async def _boolean(
        self, node: BooleanNode, label: str, initial: Any, *, required: bool
    ) -> bool | Unset | None:
        optional = _starts_left_out(initial, required=required)
        default = {True: "y", False: "n"}.get(initial, "") if isinstance(initial, bool) else ""

        def check(text: str) -> None:
            answer = text.strip().lower()
            if answer in _YES or answer in _NO or (answer == "" and (optional or node.nullable)):
                return
            raise FieldError("Answer y or n")

        answer = await self._prompt_or_null(
            node, initial, f"{label} [y/n]", default=default, validator=check
        )
        if answer is None:
            return None
        answer = answer.strip().lower()
        if answer == "":
            return no_value(node, optional=optional)
        return answer in _YES

    async def _choice(self, node: ChoiceNode, label: str, initial: Any, *, required: bool) -> Any:
        if node.fixed:
            return node.choices[0].value
        labels = [choice.label for choice in node.choices]
        default = choice_index(node, initial)
        optional = node.nullable or not required
        index = await self._pick(node, initial, label, labels, default, optional=optional)
        if index is None:
            return no_value(node, optional=_starts_left_out(initial, required=required))
        return node.choices[index].value

    async def _pick(
        self,
        node: ChoiceNode | UnionNode,
        initial: Any,
        label: str,
        labels: list[str],
        default: int | None,
        *,
        optional: bool,
    ) -> int | None:
        self.echo(f"{label}:")
        for i, text in enumerate(labels, start=1):
            self.echo(f"  {i}) {text}")

        def check(text: str) -> None:
            if _parse_pick(text, labels) is None and not (optional and text.strip() == ""):
                raise FieldError(f"Enter 1-{len(labels)}")

        number = "" if default is None else str(default + 1)
        text = await self._prompt_or_null(node, initial, "Choice", default=number, validator=check)
        return None if text is None else _parse_pick(text, labels)

    async def _multi_choice(
        self, node: ArrayNode, label: str, initial: Any, *, required: bool
    ) -> list[Any] | Unset | None:
        items = node.items
        assert isinstance(items, ChoiceNode)  # multi_choice
        self.echo(f"{label} (numbers, comma-separated):")
        for i, choice in enumerate(items.choices, start=1):
            self.echo(f"  {i}) {choice.label}")
        values = [c.value for c in items.choices]
        selected = initial if isinstance(initial, list) else []
        indexes = [choice_index(items, value) for value in selected]
        default = ",".join(str(index + 1) for index in indexes if index is not None)

        def parse(text: str) -> list[int]:
            picks = [part.strip() for part in text.split(",") if part.strip()]
            indexes = [int(p) - 1 for p in picks if p.isdecimal()]
            if len(indexes) != len(picks) or any(not 0 <= i < len(values) for i in indexes):
                raise FieldError(f"Enter numbers 1-{len(values)}")
            return list(dict.fromkeys(indexes))

        text = await self._prompt_or_null(
            node, initial, "Choices", default=default, validator=parse
        )
        if text is None:
            return None
        picked = [values[i] for i in parse(text)]
        return picked or _empty(node, initial, required=required)

    async def _array(
        self, node: ArrayNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> list[Any] | Unset | None:
        optional = _starts_left_out(initial, required=required)
        if (
            (node.nullable or optional)
            and node.min_items
            and not await self._confirm(
                f"Fill in {label or 'this'}", default=isinstance(initial, list)
            )
        ):
            return no_value(node, optional=optional)
        items: list[Any] = []
        start = dict(enumerate(initial)) if isinstance(initial, list) else {}
        for value in (await self._kept(node.items, label, "[{}]", start)).values():
            with self._at(len(items)):
                item = await self.ask(
                    node.items, f"{label}[{len(items)}]", value, required=True, depth=depth + 1
                )
            items.append(None if item is UNSET else item)
        while (node.max_items is None or len(items) < node.max_items) and (
            len(items) < (node.min_items or 0) or await self._confirm(f"Add an item to {label}")
        ):
            with self._at(len(items)):
                item = await self.ask(
                    node.items, f"{label}[{len(items)}]", UNSET, required=True, depth=depth + 1
                )
            items.append(None if item is UNSET else item)
        return items or _empty(node, initial, required=required)

    async def _tuple(
        self, node: TupleNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> list[Any] | Unset | None:
        optional = _starts_left_out(initial, required=required)
        if (node.nullable or optional) and not await self._confirm(
            f"Fill in {label or 'this'}", default=isinstance(initial, list | tuple)
        ):
            return no_value(node, optional=optional)
        items: list[Any] = []
        for i, position in enumerate(node.positions):
            start_value = _at(initial, i)
            with self._at(i):
                item = await self.ask(
                    position, f"{label}[{i}]", start_value, required=True, depth=depth
                )
            items.append(item)
        extra = list(initial[len(node.positions) :]) if isinstance(initial, list | tuple) else []
        if node.rest is not None:
            start = {len(node.positions) + i: v for i, v in enumerate(extra)}
            for value in (await self._kept(node.rest, label, "[{}]", start)).values():
                with self._at(len(items)):
                    item = await self.ask(
                        node.rest, f"{label}[{len(items)}]", value, required=True, depth=depth + 1
                    )
                items.append(None if item is UNSET else item)
            while (node.max_items is None or len(items) < node.max_items) and (
                len(items) < (node.min_items or 0) or await self._confirm(f"Add an item to {label}")
            ):
                with self._at(len(items)):
                    item = await self.ask(
                        node.rest, f"{label}[{len(items)}]", UNSET, required=True, depth=depth + 1
                    )
                items.append(None if item is UNSET else item)
        elif node.allow_extra:
            items.extend(extra)
        return items

    async def _map(
        self, node: ObjectNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> dict[str, Any] | Unset | None:
        any_key = node.additional
        assert any_key is not None  # is_map

        def check_key(text: str) -> None:
            if not text.strip():
                raise FieldError("Enter a key")
            if error := key_error(node, text):
                raise FieldError(error)

        result: dict[str, Any] = {}
        start = initial if isinstance(initial, dict) else {}
        for key, value in (await self._kept(any_key, label, ".{}", start)).items():
            value_node = node.value_node(key) or any_key
            with self._at(key):
                result[key] = await self.ask(
                    value_node, f"{label}.{key}", value, required=True, depth=depth + 1
                )
        while await self._confirm(f"Add an entry to {label}"):
            key = await self._prompt("Key", validator=check_key)
            if key in result:
                self.echo(f"  {key} is already there, this changes it")
            with self._at(key):
                result[key] = await self.ask(
                    node.value_node(key) or any_key,
                    f"{label}.{key}",
                    result.get(key, UNSET),
                    required=True,
                    depth=depth + 1,
                )
        return result or _empty(node, initial, required=required)

    async def _object(
        self, node: ObjectNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> Any | Unset:
        # an optional object is asked for first: it may contain itself without end
        optional = _starts_left_out(initial, required=required)
        if (node.nullable or optional) and not await self._confirm(
            f"Fill in {label or 'this'}", default=isinstance(initial, dict)
        ):
            return no_value(node, optional=optional)
        if label:
            self.echo(f"{label}:")
        values = initial if isinstance(initial, dict) else {}
        result: dict[str, Any] = {}
        for prop in node.properties:
            if prop.node.meta.read_only:  # not asked: keep a starting value
                if prop.name in values:
                    result[prop.name] = values[prop.name]
                    self._keep(prop.name)
                continue
            name = f"{'  ' * depth}{prop.label}{' *' if prop.required else ''}"
            with self._at(prop.name):
                value = await self.ask(
                    prop.node,
                    name,
                    values.get(prop.name, UNSET),
                    required=prop.required,
                    depth=depth + 1,
                )
            if value is not UNSET:
                result[prop.name] = value
        # keep the extra starting values, if free keys are allowed
        declared = {prop.name for prop in node.properties}
        extra = {k: v for k, v in values.items() if k not in declared and node.value_node(k)}
        for key in extra:
            self._keep(key)
        return result | extra

    async def _union(
        self, node: UnionNode, label: str, initial: Any, *, required: bool, depth: int
    ) -> Any | Unset:
        variants = node.variants
        optional = node.nullable or not required
        # empty input means none, not the first variant, unless there's a value to start from
        default = None if optional and initial is UNSET else variant_index(node, initial)
        outer = self._shown.get(self._path, ())  # this union is a variant itself
        before = self._before.get(self._path, ())
        picked = (
            default is not None
            and initial is not UNSET
            and len(before) > len(outer)
            and before[: len(outer)] == outer
        )
        if picked:
            default = before[len(outer)]
        labels = [variant.label for variant in variants]
        index = await self._pick(node, initial, label or "Kind", labels, default, optional=optional)
        if index is None:
            return no_value(node, optional=_starts_left_out(initial, required=required))
        self._shown[self._path] = (*outer, index)
        if picked or index != default or initial is UNSET:
            self._explicit.add(self._path)
        # another variant than the starting value's starts empty
        start = initial if index == default else UNSET
        variant = variants[index].node
        required = required or variant_needs_value(
            variant, can_leave_out=can_be_left_out(node, required=required)
        )
        return await self.ask(variant, label, start, required=required, depth=depth)

    async def _kept[K: (str, int)](
        self, node: FormNode, label: str, suffix: str, entries: dict[K, Any]
    ) -> dict[K, Any]:
        """The entries of a list or map that the user doesn't remove (``node``: of an entry)."""
        if not entries or self.rounds < 2:  # noqa: PLR2004
            return entries
        if not await self._confirm(f"Remove entries from {label or 'this'}"):
            return entries
        is_secret = node.meta.write_only or (isinstance(node, StringNode) and node.secret)
        shows_values = isinstance(node, StringNode | NumberNode) and not is_secret
        kept: dict[K, Any] = {}
        for key, value in entries.items():
            question = f"Keep {label}{suffix.format(key)}"
            if shows_values and value is not None:
                question += f" ({value})"
            if await self._confirm(question, default=True):
                kept[key] = value
        self._move_picked(list(entries), list(kept))
        return kept

    def _move_picked(self, entries: Sequence[str | int], kept: Sequence[str | int]) -> None:
        """The entries of the current list or map are only the ``kept`` ones now."""
        moved = {key: entries[i] if isinstance(key, int) else key for i, key in enumerate(kept)}
        count = len(self._path)
        before: dict[Path, tuple[int, ...]] = {}
        for path, indexes in self._before.items():
            if path[:count] != self._path or len(path) == count or path[count] not in entries:
                before[path] = indexes
            elif path[count] in moved:
                before[*path[:count], moved[path[count]], *path[count + 1 :]] = indexes
        self._before = before

    async def _confirm(self, question: str, *, default: bool = False) -> bool:
        def check(text: str) -> None:
            if text.strip().lower() not in ("", *_YES, *_NO):
                raise FieldError("Answer y or n")

        answer = await self._prompt(f"{question}? [{'Y/n' if default else 'y/N'}]", validator=check)
        answer = answer.strip().lower()
        return default if answer == "" else answer in _YES


_ESCAPED = re.compile(r"\\+-")
"""A ``-`` that is meant as text: the first backslash is taken away."""


def _shown(default: str, *, secret: bool) -> str:
    if default == "":
        return ""
    return " [********]" if secret else f" [{default}]"


def _validator(check: Callable[[str], object]) -> Validator:
    """A prompt-toolkit validator from a function raising :class:`FieldError`."""

    class _Check(Validator):
        def validate(self, document: Document) -> None:
            try:
                check(document.text)
            except FieldError as exc:
                # cursor at the end, to correct the input from there
                raise PromptValidationError(
                    cursor_position=len(document.text), message=str(exc)
                ) from None

    return _Check()


def _starts_left_out(initial: Any, *, required: bool) -> bool:
    return not required and initial is UNSET


def _empty(node: ArrayNode | ObjectNode, initial: Any, *, required: bool) -> Any:
    return empty_collection(
        node,
        initial,
        optional=_starts_left_out(initial, required=required),
        can_leave_out=can_be_left_out(node, required=required),
    )


def _at(values: Any, index: int) -> Any:
    return values[index] if isinstance(values, list | tuple) and index < len(values) else UNSET


def _parse_pick(text: str, labels: list[str]) -> int | None:
    text = text.strip()
    if text.isdecimal() and 1 <= int(text) <= len(labels):
        return int(text) - 1
    if text in labels:
        return labels.index(text)
    matches = [i for i, label in enumerate(labels) if label.lower() == text.lower()]
    return matches[0] if len(matches) == 1 else None
