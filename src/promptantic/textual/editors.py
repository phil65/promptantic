"""One Textual editor per kind of form node.

Every editor shows its field, checks it while the user types (the field's own
constraints, from :func:`~promptantic.form.field_errors`), and gives its current
value (:meth:`Editor.get_value`). The whole value is validated on submit.

A schema may come from somebody else (e.g. an agent's request). Its texts are shown as
they are, never parsed as Textual markup (:func:`_content`), and nested parts are only
built when they're needed (:meth:`Editor.child_editor`): a schema can contain itself.
"""

import contextlib
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast

from rich.highlighter import Highlighter
from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.events import Paste  # noqa: TC002  # Textual reads the signatures of handlers
from textual.widget import Widget
from textual.widgets import Button, Collapsible, Input, Label, Select, SelectionList, Static, Switch

from promptantic.form import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    ChoiceNode,
    FieldError,
    NullNode,
    NumberNode,
    ObjectNode,
    StringNode,
    TupleNode,
    UnionNode,
    can_be_left_out,
    choice_index,
    empty_collection,
    field_errors,
    format_text,
    key_error,
    no_value,
    plain_text,
    text_value,
    variant_index,
    variant_needs_value,
)
from promptantic.form.picked import default_picks, picks_inside, without_first


if TYPE_CHECKING:
    from collections.abc import Callable

    from textual.app import ComposeResult

    from promptantic.form import FormNode, Path, Picked
    from promptantic.form.nodes import Unset, Variant


type Registry = Callable[[Path, Editor], None]
"""Called by every editor on mount (kept for callers that pass one)."""


def _noop_register(_path: Path, _editor: Editor) -> None:
    pass


class _OtherVariant(Enum):
    OTHER = "OTHER"


OTHER_VARIANT: Final = _OtherVariant.OTHER
"""Marker returned by :meth:`Editor.resolve` for an error belonging to an unpicked union variant."""

type Resolved = Editor | Literal[_OtherVariant.OTHER]

_PYDANTIC_VARIANT_NAMES: Final = {
    "integer": "int",
    "number": "float",
    "string": "str",
    "boolean": "bool",
}


def _variant_names(variant: Variant) -> set[str]:
    """Names pydantic may put in an error path for ``variant``."""
    names = {variant.label}
    if variant.node.meta.title:
        names.add(variant.node.meta.title)
    if py_name := _PYDANTIC_VARIANT_NAMES.get(variant.label):
        names.add(py_name)
    return names


_OPEN_SECTIONS = 50
"""Nested sections a form builds by itself; further ones are built when opened."""
_OPEN_DEPTH = 10
"""How deep these may be nested (Textual gets very slow with deep nesting)."""
_OPEN_FIELDS = 200
"""Fields in these sections (Textual needs some milliseconds for each)."""
_MAX_ROWS = 200
"""Entries of a list or map with an editor each. Longer ones are edited as JSON."""


def _content(text: object) -> Content:
    """Text from the schema or a message for a widget, which would parse a ``str`` as markup."""
    return Content(plain_text(text))


class Editor(Widget):
    """Base of all editors: a node, its path in the value, and an error line."""

    DEFAULT_CSS = """
    Editor { height: auto; }
    Editor > .pa-errors { color: $text-error; height: auto; }
    Editor > .pa-errors.-empty { display: none; }
    """

    required = True
    """The value must have this part (set by the containing editor)."""
    can_leave_out = False
    """Can be left out, without getting a default back (set by the containing object)."""
    optional = False
    """Can be left out, and has no starting value (set by the containing editor)."""

    picks: Picked = {}  # noqa: RUF012  # replaced, not changed
    """The variants in the starting value, as far as they're known (set by the containing
    editor)."""

    def __init__(
        self,
        node: FormNode,
        path: Path,
        initial: Any,
        register: Registry = _noop_register,
    ) -> None:
        super().__init__()
        self.node = node
        self.path = path
        self.initial = initial
        self._register = register
        # these two count in the outermost editor
        self.python_patterns = False  # see FormTarget.python_patterns
        self._sections = 0  # built so far
        self._fields_built = 0  # in these sections

    def on_mount(self) -> None:
        self._register(self.path, self)

    def errors_widget(self) -> Static:
        return Static("", classes="pa-errors -empty")

    def get_value(self) -> Any | Unset:
        """The value entered so far (:data:`UNSET`: nothing).

        Raises:
            FieldError: Input that can't become a value (e.g. text in a number field).
        """
        raise NotImplementedError

    def child_editors(self) -> list[Editor]:
        """Direct active child editors of this editor."""
        return []

    def _parts(self) -> list[tuple[str | int, Editor]]:
        """The editors of the value's parts, with their keys in it."""
        return []

    def picked(self) -> Picked:
        """The variants of unions, by their path in this editor's value.

        Those the user picked, and the known ones of the starting value.
        """
        return {
            (key, *path): indexes
            for key, editor in self._parts()
            for path, indexes in editor.picked().items()
        }

    def _handles(self, part: str | int) -> bool:
        """Whether ``part`` directly names one of this editor's children."""
        del part
        return False

    def resolve(self, path: Path) -> Resolved:
        """The editor for ``path`` inside this editor, or :data:`OTHER_VARIANT`."""
        return self

    def _nothing(self) -> Unset | None:
        """The value while nothing is entered."""
        return no_value(self.node, optional=self.optional)

    def show_errors(self, messages: list[str]) -> None:
        errors = self.query_children(".pa-errors").first(Static)
        errors.update(_content("\n".join(messages)))
        errors.set_class(not messages, "-empty")

    def check(self) -> None:
        """Show what's wrong with this field alone (on every change)."""
        try:
            value = self.get_value()
        except FieldError as exc:
            self.show_errors([str(exc)])
            return
        python = self._enclosing_editors()[-1].python_patterns
        self.show_errors(
            [] if value is UNSET else field_errors(self.node, value, python_patterns=python)
        )

    def _enclosing_editors(self) -> list[Editor]:
        """This editor and those it's part of, up to the outermost one."""
        return [widget for widget in self.ancestors_with_self if isinstance(widget, Editor)]

    def child_editor(
        self,
        node: FormNode,
        path: Path,
        initial: Any,
        *,
        required: bool = True,
        opened: bool = False,
    ) -> Editor:
        """The editor for a part of this one (when composing, or later when mounted).

        A section that doesn't have to be built yet becomes a :class:`ClosedEditor`: one
        that isn't part of the starting value, inside a section with the same fields (the
        schema contains itself), and all beyond :data:`_OPEN_SECTIONS` or
        :data:`_OPEN_DEPTH`.

        Args:
            node: The part's node.
            path: Its path in the value.
            initial: Its starting value, or :data:`UNSET`.
            required: Whether the value must have this part. An optional one without a
                starting value starts without a value (an object or tuple: switched off).
            opened: The user asked for this part: build it in any case.
        """
        given = initial is not UNSET
        picks = picks_inside(self.picks, path[len(self.path) :])
        if not given:
            initial, picks = node.meta.default, default_picks(node)
        optional = not required and initial is UNSET
        match node:
            case ObjectNode() if not node.is_map:
                off = (node.nullable or optional) and not isinstance(initial, dict)
                section = not off
            case TupleNode():
                section = not (node.nullable or optional) or isinstance(initial, list | tuple)
            case _:
                section = False
        if section and not opened and not self._builds_section(node, given=given):
            closed = ClosedEditor(node, path, initial, self._register)
            closed.required, closed.optional, closed.picks = required, optional, picks
            return closed
        if isinstance(node, TupleNode) and optional:
            editor: Editor = SwitchedEditor(node, path, initial, self._register)
        else:
            editor = make_editor(node, path, initial, self._register)
        editor.required, editor.optional, editor.picks = required, optional, picks
        return editor

    def _builds_section(self, node: FormNode, *, given: bool) -> bool:
        editors = self._enclosing_editors()
        if not given and isinstance(node, ObjectNode):
            names = [prop.name for prop in node.properties]
            for editor in editors:
                if isinstance(editor, ObjectEditor) and names == editor.names:
                    return False
        if len(editors) > _OPEN_DEPTH:
            return False
        outermost = editors[-1]
        fields = len(node.properties) if isinstance(node, ObjectNode) else 1
        if outermost._fields_built + fields > _OPEN_FIELDS:
            return False
        outermost._sections += 1
        outermost._fields_built += fields
        return outermost._sections <= _OPEN_SECTIONS


def make_editor(  # noqa: PLR0911
    node: FormNode, path: Path, initial: Any, register: Registry = _noop_register
) -> Editor:
    """The editor for ``node`` (``initial``: its starting value, or :data:`UNSET`)."""
    if initial is UNSET:
        initial = node.meta.default
    match node:
        case ArrayNode() | ObjectNode(is_map=True) if (
            isinstance(initial, list | dict) and len(initial) > _MAX_ROWS
        ):
            editor = TextEditor(AnyNode(node.meta, node.nullable), path, initial, register)
            item = node.items if isinstance(node, ArrayNode) else node.additional
            plain = isinstance(item, StringNode | NumberNode | BooleanNode | ChoiceNode)
            editor.masked = (
                not plain
                or (isinstance(item, StringNode) and item.secret)
                or item.meta.write_only
                or node.meta.write_only
            )
            return editor
        case StringNode() | NumberNode() | AnyNode():
            return TextEditor(node, path, initial, register)
        case BooleanNode():
            return BooleanEditor(node, path, initial, register)
        case ChoiceNode():
            return ChoiceEditor(node, path, initial, register)
        case NullNode():
            return NullEditor(node, path, initial, register)
        case ArrayNode() if node.multi_choice:
            return MultiChoiceEditor(node, path, initial, register)
        case TupleNode(nullable=True):
            return SwitchedEditor(node, path, initial, register)
        case ArrayNode() | TupleNode():
            return ListEditor(node, path, initial, register)
        case ObjectNode() if node.is_map:
            return MapEditor(node, path, initial, register)
        case ObjectNode():
            return ObjectEditor(node, path, initial, register)
        case UnionNode():
            return UnionEditor(node, path, initial, register)


def _hint(node: FormNode) -> str:
    """Placeholder text: an example, the format, or what kind of value goes here."""
    if node.meta.examples:
        return f"e.g. {node.meta.examples[0]}"
    match node:
        case StringNode(format=str(fmt)):
            return {
                "date": "YYYY-MM-DD",
                "date-time": "YYYY-MM-DDThh:mm:ss",
                "time": "hh:mm:ss",
            }.get(fmt, fmt)
        case NumberNode(integer=True):
            return "whole number"
        case NumberNode() | StringNode() if isinstance(
            node, NumberNode
        ) or node.meta.extensions.get("decimal"):
            return "number"
        case AnyNode():
            return "JSON"
        case _:
            return ""


class _ShowControls(Highlighter):
    """An input has one line: line breaks in its value are shown as a character.

    So are control characters (it has a value, not a text to clean).
    """

    def highlight(self, text: Text) -> None:
        text.plain = plain_text(text.plain).replace("\n", "↵")


class _Input(Input):
    """An input that keeps all lines of a pasted text (Textual's keeps the first one)."""

    def __init__(self, value: str, *, is_json: bool = False, **kwargs: Any) -> None:
        super().__init__(value, highlighter=_ShowControls(), compact=True, **kwargs)
        self.is_json = is_json

    def _on_paste(self, event: Paste) -> None:
        event.stop()
        event.prevent_default()
        # without the end of the last line, which is often copied, too
        text = event.text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        self.replace(text.replace("\n", " ") if self.is_json else text, *self.selection)


class TextEditor(Editor):
    """Typed input: text, numbers, or free JSON."""

    node: StringNode | NumberNode | AnyNode
    masked = False
    """Shown as a secret (a long list whose items have secrets, or may have some)."""

    def compose(self) -> ComposeResult:
        node = self.node
        input_type = "text"
        if isinstance(node, NumberNode):
            input_type = "integer" if node.integer else "number"
        yield _Input(
            format_text(node, self.initial),
            is_json=isinstance(node, AnyNode)
            or (isinstance(node, StringNode) and node.content_media_type == "application/json"),
            placeholder=plain_text(_hint(node)),
            password=(
                self.masked
                or node.meta.write_only
                or (isinstance(node, StringNode) and node.secret)
            ),
            type=input_type,
        )
        yield self.errors_widget()

    def picked(self) -> Picked:
        """Those of the starting value, if it's a long list or map that wasn't changed."""
        unchanged = self.query_one(Input).value == format_text(self.node, self.initial)
        return self.picks if unchanged else {}

    def get_value(self) -> Any | Unset:
        return text_value(
            self.node,
            self.query_one(Input).value,
            self.initial,
            optional=self.optional,
            can_leave_out=self.can_leave_out,
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self.check()


class BooleanEditor(Editor):
    """A switch; a three-way select when it can be ``null`` or left out, too."""

    node: BooleanNode
    _OPTIONS: ClassVar = [("Yes", True), ("No", False)]

    @property
    def _can_be_empty(self) -> bool:
        return self.node.nullable or self.optional

    def compose(self) -> ComposeResult:
        if self._can_be_empty:
            value = self.initial if isinstance(self.initial, bool) else Select.NULL
            yield Select(self._OPTIONS, value=value, prompt="(none)", compact=True)
        else:
            yield Switch(value=self.initial is True)
        yield self.errors_widget()

    def get_value(self) -> Any | Unset:
        if self._can_be_empty:
            value = self.query_one(Select).value
            return self._nothing() if value is Select.NULL else value
        return self.query_one(Switch).value


def _options(labels: list[str]) -> list[tuple[Text, int]]:
    """Options of a select, by index (as ``Text``: its type-to-search ignores ``Content``)."""
    return [(Text(plain_text(label)), i) for i, label in enumerate(labels)]


class ChoiceEditor(Editor):
    """A select of the allowed values; just the value when there's only one (``const``)."""

    node: ChoiceNode

    def compose(self) -> ComposeResult:
        choices = self.node.choices
        if self.node.fixed:
            yield Label(_content(choices[0].label), classes="pa-fixed")
        else:
            index = choice_index(self.node, self.initial)
            yield Select(
                _options([choice.label for choice in choices]),
                value=Select.NULL if index is None else index,
                prompt="(none)" if self.node.nullable else "Select…",
                compact=True,
            )
        yield self.errors_widget()

    def get_value(self) -> Any | Unset:
        if self.node.fixed:
            return self.node.choices[0].value
        index = self.query_one(Select).value
        if index is Select.NULL:
            return self._nothing()
        return self.node.choices[cast("int", index)].value

    def on_select_changed(self, event: Select.Changed) -> None:
        event.stop()
        self.check()


class MultiChoiceEditor(Editor):
    """Pick several of a fixed set (a unique list of choices)."""

    node: ArrayNode

    def compose(self) -> ComposeResult:
        items = cast("ChoiceNode", self.node.items)
        initial = self.initial if isinstance(self.initial, list) else []
        selected = {choice_index(items, value) for value in initial}
        yield SelectionList[int](*[
            (_content(choice.label), i, i in selected) for i, choice in enumerate(items.choices)
        ])
        yield self.errors_widget()

    def get_value(self) -> Any | Unset:
        items = cast("ChoiceNode", self.node.items)
        selected = sorted(self.query_one(SelectionList).selected)
        return [items.choices[i].value for i in selected] or empty_collection(
            self.node, self.initial, optional=self.optional, can_leave_out=self.can_leave_out
        )


class NullEditor(Editor):
    """Nothing to enter: the value is ``null``."""

    def compose(self) -> ComposeResult:
        yield Label("null", classes="pa-fixed")
        yield self.errors_widget()

    def get_value(self) -> Any | Unset:
        return UNSET if self.optional else None


class _Row(Horizontal):
    """One entry of a list or map editor: its editors and a remove button."""

    DEFAULT_CSS = """
    _Row { height: auto; }
    _Row > .pa-entry { width: 1fr; height: auto; }
    _Row > Button { min-width: 5; width: 5; }
    """
    untouched: Any = UNSET
    """What a new entry's editor gave before anything was entered (e.g. a default)."""


class ListEditor(Editor):
    """Items of one kind (add / remove), or the fixed positions of a tuple."""

    node: ArrayNode | TupleNode
    DEFAULT_CSS = """
    ListEditor > .pa-rows { height: auto; padding-left: 2; }
    ListEditor > .pa-add { width: auto; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(classes="pa-rows"):
            initial = self.initial if isinstance(self.initial, list | tuple) else []
            if isinstance(self.node, TupleNode):
                for i, position in enumerate(self.node.positions):
                    value = initial[i] if i < len(initial) else UNSET
                    yield self.child_editor(position, (*self.path, i), value)
                if self.node.rest is not None:
                    fixed = len(self.node.positions)
                    for i, value in enumerate(initial[fixed:], start=fixed):
                        yield self._row(value, i, opened=False)
            else:
                for i, value in enumerate(initial):
                    yield self._row(value, i, opened=False)
        if isinstance(self.node, ArrayNode) or self.node.rest is not None:
            yield Button("+ Add", classes="pa-add", compact=True)
        yield self.errors_widget()

    def _row(self, value: Any, index: int, *, opened: bool) -> _Row:
        """A row that can be removed; ``index``: its place in the value."""
        item_node = self.node.items if isinstance(self.node, ArrayNode) else self.node.rest
        assert item_node is not None
        editor = self.child_editor(item_node, (*self.path, index), value, opened=opened)
        if isinstance(editor, ObjectEditor | ClosedEditor):
            editor.heading = f"#{index + 1}"  # rather than the item schema's (class) name
        editor.add_class("pa-entry")
        return _Row(editor, Button("✕", classes="pa-remove", compact=True))

    def _renumber(self) -> None:
        for i, editor in enumerate(self._editors()):
            if isinstance(editor, ObjectEditor | ClosedEditor) and isinstance(editor.parent, _Row):
                title = f"#{i + 1}"
                editor.heading = title
                for collapsible in editor.query_children(Collapsible):
                    collapsible.title = title
                for toggle in editor.query_children(".pa-toggle"):
                    for label in toggle.query_children(Label):
                        label.update(title)

    def _editors(self) -> list[Editor]:
        rows = self.query_children(".pa-rows").first(Vertical)
        if isinstance(self.node, TupleNode):
            fixed = list(rows.query_children(Editor))
            extra = [row.query_children(Editor).first() for row in rows.query_children(_Row)]
            return fixed + extra
        return [row.query_children(Editor).first() for row in rows.query_children(_Row)]

    def child_editors(self) -> list[Editor]:
        return self._editors()

    def _parts(self) -> list[tuple[str | int, Editor]]:
        return list(enumerate(self._editors()))

    def _handles(self, part: str | int) -> bool:
        return isinstance(part, int) and 0 <= part < len(self._editors())

    def resolve(self, path: Path) -> Resolved:
        if not path:
            return self
        head, *rest = path
        if isinstance(head, int):
            editors = self._editors()
            if 0 <= head < len(editors):
                return editors[head].resolve(tuple(rest))
        return self

    def get_value(self) -> Any | Unset:
        entered = [editor.get_value() for editor in self._editors()]
        values = [None if value is UNSET else value for value in entered]
        if isinstance(self.node, ArrayNode):
            return values or empty_collection(
                self.node, self.initial, optional=self.optional, can_leave_out=self.can_leave_out
            )
        if (
            self.node.rest is None
            and self.node.allow_extra
            and isinstance(self.initial, list | tuple)
        ):
            values.extend(self.initial[len(self.node.positions) :])
        return values

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.has_class("pa-add"):
            rows = self.query_children(".pa-rows").first(Vertical)
            await rows.mount(self._row(UNSET, len(self._editors()), opened=True))
        elif event.button.has_class("pa-remove") and isinstance(event.button.parent, _Row):
            await event.button.parent.remove()
            self._renumber()
        self.check()


def _is_empty(value: Any) -> bool:
    """Whether a value is that of an editor in which nothing was entered."""
    return value is UNSET or value is None or value is False or value in ("", [], {})


class MapEditor(Editor):
    """Free keys with values of one kind (``dict[str, X]``)."""

    node: ObjectNode
    DEFAULT_CSS = """
    MapEditor > .pa-rows { height: auto; padding-left: 2; }
    MapEditor .pa-key { width: 20; }
    MapEditor > .pa-add { width: auto; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(classes="pa-rows"):
            if isinstance(self.initial, dict):
                for key, value in self.initial.items():
                    yield self._row(str(key), value, opened=False)
        yield Button("+ Add", classes="pa-add", compact=True)
        yield self.errors_widget()

    def _row(self, key: str, value: Any, *, opened: bool) -> _Row:
        value_node = (self.node.value_node(key) if key else None) or self.node.additional
        assert value_node is not None  # is_map
        editor = self.child_editor(value_node, (*self.path, key), value, opened=opened)
        editor.add_class("pa-entry")
        return _Row(
            _Input(key, placeholder="key", classes="pa-key"),
            editor,
            Button("✕", classes="pa-remove", compact=True),
        )

    def _rows(self) -> list[_Row]:
        rows = self.query_children(".pa-rows").first(Vertical)
        return list(rows.query_children(_Row))

    def child_editors(self) -> list[Editor]:
        return [row.query_children(Editor).first() for row in self._rows()]

    def _parts(self) -> list[tuple[str | int, Editor]]:
        keys = [row.query_children(Input).first().value for row in self._rows()]
        return list(zip(keys, self.child_editors(), strict=True))

    def _handles(self, part: str | int) -> bool:
        key = str(part)
        return any(row.query_children(Input).first().value == key for row in self._rows())

    def resolve(self, path: Path) -> Resolved:
        if not path:
            return self
        head, *rest = path
        key = str(head)
        for row in self._rows():
            if row.query_children(Input).first().value == key:
                return row.query_children(Editor).first().resolve(tuple(rest))
        return self

    def get_value(self) -> Any | Unset:
        result: dict[str, Any] = {}
        for row in self._rows():
            key = row.query_children(Input).first().value
            value = row.query_children(Editor).first().get_value()
            if key in result:
                raise FieldError("Every entry needs a different key")
            if key:
                if error := key_error(self.node, key):
                    raise FieldError(error)
                result[key] = None if value is UNSET else value
            elif not _is_empty(value):
                raise FieldError("Enter a key for every entry")  # not for a row left empty
        return result or empty_collection(
            self.node, self.initial, optional=self.optional, can_leave_out=self.can_leave_out
        )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.has_class("pa-add"):
            await (
                self
                .query_children(".pa-rows")
                .first(Vertical)
                .mount(row := self._row("", UNSET, opened=True))
            )
            row.untouched = _entered(row)
        elif event.button.has_class("pa-remove") and isinstance(event.button.parent, _Row):
            await event.button.parent.remove()

    async def on_input_changed(self, event: Input.Changed) -> None:
        """The key can say what its value is: another editor, unless there's a value."""
        row = event.input.parent
        if not isinstance(row, _Row) or row not in self._rows():
            return
        event.stop()
        editor = row.query_children(Editor).first()
        node = self.node.value_node(event.value) if event.value else None
        with contextlib.suppress(FieldError):  # an entry that isn't finished: kept
            if node is None or node is editor.node:
                return
            value = editor.get_value()
            if not _is_empty(value) and (row.untouched is UNSET or value != row.untouched):
                return
            new = self.child_editor(node, (*self.path, event.value), UNSET, opened=True)
            new.add_class("pa-entry")
            await row.mount(new, after=event.input)  # before the old one, which counts no more
            await editor.remove()
            row.untouched = _entered(row)


def _entered(row: _Row) -> Any | Unset:
    """The value in a map's row; ``UNSET`` if there's none that is valid."""
    try:
        return row.query_children(Editor).first().get_value()
    except FieldError:
        return UNSET


class ObjectEditor(Editor):
    """Named fields; nested objects fold (the outermost one doesn't).

    Fields with only one possible value (``const``, e.g. a union's discriminator) aren't
    shown; their value is still part of the result. An object that may be ``null``, or
    is optional without a starting value, starts with a switch: off means ``null`` or no
    value, on shows its fields. They're built when it's switched on for the first time.
    """

    node: ObjectNode
    fold = True
    """Show as a folding section (off at the root and for a union's chosen variant)."""
    heading: str | None = None
    """Title of the folding section (the field's label, set by the containing object)."""

    DEFAULT_CSS = """
    ObjectEditor .pa-field { height: auto; margin: 0 0 1 0; }
    ObjectEditor .pa-label { text-style: bold; }
    ObjectEditor .pa-help { color: $text-muted; }
    ObjectEditor Collapsible { padding-left: 1; }
    ObjectEditor > .pa-toggle { height: auto; }
    ObjectEditor .pa-fields { height: auto; }
    ObjectEditor .pa-fields.-off { display: none; }
    """

    @property
    def names(self) -> list[str]:
        """The names of the object's fields."""
        return [prop.name for prop in self.node.properties]

    @property
    def _switched(self) -> bool:
        return self.node.nullable or self.optional

    def compose(self) -> ComposeResult:
        self._editors: dict[str, Editor] = {}
        enabled = not self._switched or isinstance(self.initial, dict)
        self._built = enabled
        if self._switched:
            with Horizontal(classes="pa-toggle"):
                yield Switch(value=enabled, classes="pa-enabled")
                yield Label(_content(self.heading or self.node.meta.title or "Fill in"))
        fields = Vertical(*(self._fields() if enabled else ()), classes="pa-fields")
        fields.set_class(not enabled, "-off")
        if self.path and self.fold and not self._switched:
            yield _section(self.heading or self.node.meta.title or "", fields, collapsed=False)
        else:
            yield fields
        yield self.errors_widget()

    def _fields(self) -> list[Widget]:
        initial = self.initial if isinstance(self.initial, dict) else {}
        widgets: list[Widget] = []
        for prop in self.node.properties:
            if prop.node.meta.read_only:
                continue
            editor = self.child_editor(
                prop.node,
                (*self.path, prop.name),
                initial.get(prop.name, UNSET),
                required=prop.required,
            )
            editor.can_leave_out = can_be_left_out(prop.node, required=prop.required)
            self._editors[prop.name] = editor
            if isinstance(prop.node, ChoiceNode) and prop.node.fixed:
                editor.display = False
                widgets.append(editor)
                continue
            label = f"{prop.label}{' *' if prop.required else ''}"
            parts: list[Widget] = []
            if isinstance(editor, ObjectEditor | ClosedEditor):
                editor.heading = label  # its section (or switch) carries the label
            else:
                parts.append(Label(_content(label), classes="pa-label"))
            if description := prop.node.meta.description:
                parts.append(Static(_content(description), classes="pa-help"))
            parts.append(editor)
            widgets.append(Vertical(*parts, classes="pa-field"))
        return widgets

    def _enabled(self) -> bool:
        if not self._switched:
            return True
        return self.query_children(".pa-toggle").first().query_children(Switch).first().value

    def child_editors(self) -> list[Editor]:
        return list(self._editors.values()) if self._enabled() else []

    def _parts(self) -> list[tuple[str | int, Editor]]:
        return list(self._editors.items()) if self._enabled() else []

    def picked(self) -> Picked:
        """Those of the fields without an editor, too, which keep a starting value."""
        if not self._enabled():
            return {}
        kept = {path: found for path, found in self.picks.items() if path[0] not in self._editors}
        return {**kept, **super().picked()}

    def _handles(self, part: str | int) -> bool:
        return isinstance(part, str) and part in self._editors

    def resolve(self, path: Path) -> Resolved:
        if not path or not self._enabled():
            return self
        head, *rest = path
        if isinstance(head, str) and (editor := self._editors.get(head)) is not None:
            if not editor.display:
                return self
            return editor.resolve(tuple(rest))
        return self

    def get_value(self) -> Any | Unset:
        if not self._enabled():
            return self._nothing()
        result: dict[str, Any] = {}
        if isinstance(self.initial, dict):
            # keep the extra starting values (no editor for them), if free keys are allowed
            declared = {prop.name for prop in self.node.properties}
            extra = [k for k in self.initial if k not in declared and self.node.value_node(k)]
            result.update({key: self.initial[key] for key in extra})
        for name, editor in self._editors.items():
            value = editor.get_value()
            if value is not UNSET:
                result[name] = value
        if isinstance(self.initial, dict):  # fields without an editor keep a starting value
            for prop in self.node.properties:
                if prop.node.meta.read_only and prop.name in self.initial:
                    result[prop.name] = self.initial[prop.name]
        return result

    async def on_switch_changed(self, event: Switch.Changed) -> None:
        if not event.switch.has_class("pa-enabled"):
            return
        event.stop()
        fields = self.query_children(".pa-fields").first()
        fields.set_class(not event.value, "-off")
        if event.value and not self._built:
            self._built = True
            await fields.mount(*self._fields())


class UnionEditor(Editor):
    """Pick the kind first, then fill that kind's editor.

    One that can be ``null`` or left out starts with no kind, unless it has a value.
    """

    node: UnionNode
    DEFAULT_CSS = "UnionEditor > .pa-variant { height: auto; padding-left: 2; margin: 1 0 0 0; }"

    def compose(self) -> ComposeResult:
        variants = self.node.variants
        index = self._initial_variant()
        self._shown: int | None = index if isinstance(index, int) else None
        # the variant of a starting value can be a guess, until the user picks one
        self._is_picked = self.initial is UNSET or () in self.picks
        yield Select(
            _options([variant.label for variant in variants]),
            value=index,
            allow_blank=self.node.nullable or self.optional,
            prompt="(none)",
            compact=True,
        )
        with Vertical(classes="pa-variant"):
            if isinstance(index, int):
                yield self._variant_editor(index, self.initial, opened=False)
        yield self.errors_widget()

    def _initial_variant(self) -> int | Any:
        """The variant the initial value belongs to (:func:`variant_index`, if it isn't known)."""
        if known := self.picks.get(()):
            return known[0]
        nothing = self.initial is UNSET and (self.optional or self.node.nullable)
        index = None if nothing else variant_index(self.node, self.initial)
        return Select.NULL if index is None else index

    def _active_editor(self) -> Editor | None:
        holder = self.query_children(".pa-variant").first(Vertical)
        editors = list(holder.query_children(Editor))
        return editors[0] if editors else None

    def child_editors(self) -> list[Editor]:
        active = self._active_editor()
        return [active] if active is not None else []

    def picked(self) -> Picked:
        active = self._active_editor()
        if active is None or self._shown is None:
            return {}
        inside = active.picked()
        if self._is_picked or () in inside:
            return {**inside, (): (self._shown, *inside.get((), ()))}
        return inside

    def _handles(self, part: str | int) -> bool:
        active = self._active_editor()
        if active is None or self._shown is None:
            return False
        if str(part) in _variant_names(self.node.variants[self._shown]):
            return True
        return active._handles(part)

    def resolve(self, path: Path) -> Resolved:
        if not path:
            return self
        active = self._active_editor()
        if active is None or self._shown is None:
            return self
        head, *rest = path
        head_str = str(head)
        variants = self.node.variants
        if head_str in _variant_names(variants[self._shown]):
            return active.resolve(tuple(rest))
        if active._handles(head):
            return active.resolve(path)
        if any(
            i != self._shown and head_str in _variant_names(variant)
            for i, variant in enumerate(variants)
        ):
            return OTHER_VARIANT
        return self

    def get_value(self) -> Any | Unset:
        active = self._active_editor()
        if active is None:
            return self._nothing()
        return active.get_value()

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.parent is not self:
            return
        event.stop()
        index = event.value if isinstance(event.value, int) else None
        if index == self._shown:  # e.g. the Changed posted on mount: keep the initial values
            return
        self._shown = index
        self._is_picked = True
        holder = self.query_children(".pa-variant").first(Vertical)
        await holder.remove_children()
        if isinstance(event.value, int):
            await holder.mount(self._variant_editor(event.value, UNSET, opened=True))

    def _variant_editor(self, index: int, initial: Any, *, opened: bool) -> Editor:
        variant = self.node.variants[index]
        needed = variant_needs_value(variant.node, can_leave_out=self.can_leave_out)
        editor = self.child_editor(
            variant.node, self.path, initial, required=self.required or needed, opened=opened
        )
        if isinstance(editor, ObjectEditor):
            editor.fold = False  # the select above already names it
        elif isinstance(editor, ClosedEditor):
            editor.heading = variant.label
        editor.can_leave_out = self.can_leave_out and not needed
        if initial is not UNSET:
            editor.picks = without_first(self.picks)
        return editor


class ClosedEditor(Editor):
    """A closed section whose editor is built when the user opens it.

    Until then its value is the starting value.
    """

    node: ObjectNode | TupleNode
    heading: str | None = None
    """Title of the section (see :attr:`ObjectEditor.heading`)."""

    DEFAULT_CSS = "ClosedEditor Collapsible { padding-left: 1; }"

    _editor: Editor | None = None

    def compose(self) -> ComposeResult:
        self._holder = Vertical(classes="pa-fields")
        self._holder.styles.height = "auto"
        yield _section(
            self.heading or self.node.meta.title or "Fill in", self._holder, collapsed=True
        )
        yield self.errors_widget()

    async def on_collapsible_expanded(self, event: Collapsible.Expanded) -> None:
        if event.collapsible.parent is not self or self._editor is not None:
            return
        event.stop()
        editor = self.child_editor(
            self.node, self.path, self.initial, required=not self.optional, opened=True
        )
        if isinstance(editor, ObjectEditor):
            editor.fold = False  # it's in this section
        self._editor = editor
        await self._holder.mount(editor)

    def get_value(self) -> Any | Unset:
        if self._editor is not None:
            return self._editor.get_value()
        return self.initial

    def child_editors(self) -> list[Editor]:
        return [] if self._editor is None else [self._editor]

    def picked(self) -> Picked:
        return self.picks if self._editor is None else self._editor.picked()

    def _handles(self, part: str | int) -> bool:
        return self._editor is not None and self._editor._handles(part)

    def resolve(self, path: Path) -> Resolved:
        return self if self._editor is None else self._editor.resolve(path)


class SwitchedEditor(ClosedEditor):
    """A tuple that may be ``null`` or left out: a switch, and its positions while it's on.

    Empty positions can't tell: some have a value from the start (a boolean, a default).
    """

    node: TupleNode
    DEFAULT_CSS = """
    SwitchedEditor > .pa-toggle { height: auto; }
    SwitchedEditor > .pa-fields.-off { display: none; }
    """

    def compose(self) -> ComposeResult:
        on = isinstance(self.initial, list | tuple)
        with Horizontal(classes="pa-toggle"):
            yield Switch(value=on, classes="pa-enabled")
            yield Label(_content(self.heading or self.node.meta.title or "Fill in"))
        self._holder = Vertical(classes="pa-fields")
        self._holder.styles.height = "auto"
        self._holder.set_class(not on, "-off")
        with self._holder:
            if on:
                yield self._build()
        yield self.errors_widget()

    def _build(self) -> Editor:
        node = replace(self.node, nullable=False)
        self._editor = ListEditor(node, self.path, self.initial, self._register)
        self._editor.picks = self.picks
        return self._editor

    def _enabled(self) -> bool:
        return self.query_children(".pa-toggle").first().query_children(Switch).first().value

    async def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.parent is None or event.switch.parent.parent is not self:
            return
        event.stop()
        self._holder.set_class(not event.value, "-off")
        if event.value and self._editor is None:
            await self._holder.mount(self._build())

    def get_value(self) -> Any | Unset:
        return super().get_value() if self._enabled() else self._nothing()

    def child_editors(self) -> list[Editor]:
        return super().child_editors() if self._enabled() else []

    def picked(self) -> Picked:
        return super().picked() if self._enabled() else {}

    def _handles(self, part: str | int) -> bool:
        return self._enabled() and super()._handles(part)

    def resolve(self, path: Path) -> Resolved:
        return super().resolve(path) if self._enabled() else self


def _section(title: str, body: Widget, *, collapsed: bool) -> Collapsible:
    # Collapsible takes Content too, only its annotation doesn't say so
    return Collapsible(body, title=cast("str", _content(title)), collapsed=collapsed)
