"""The form as a Textual widget, a modal screen, and a small inline app.

* :class:`FormView`: embed it in any Textual app; it posts :class:`FormView.Submitted`
  (with the validated result) or :class:`FormView.Cancelled`.
* :class:`FormScreen`: a modal around it that dismisses with the result (``None`` when
  cancelled), e.g. for an agent's elicitation in a chat app.
* :func:`fill_inline`: fill a form from a plain CLI; renders below the prompt.
"""

from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Label, Static

from promptantic.exceptions import PromptanticError
from promptantic.form import (
    UNSET,
    FieldError,
    FormCancelledError,
    FormValidationError,
    build_form,
    plain_text,
    target_for,
)
from promptantic.form.picked import default_picks
from promptantic.textual.editors import OTHER_VARIANT, Editor, make_editor


if TYPE_CHECKING:
    from collections.abc import Mapping

    from textual.app import ComposeResult

    from promptantic.form import FormTarget


def _mark_field_errors(editor: Editor) -> bool:
    """Mark every innermost editor whose ``get_value()`` raises :class:`FieldError`."""
    child_failed = False
    for child in editor.child_editors():
        if _mark_field_errors(child):
            child_failed = True
    if child_failed:
        return True
    try:
        editor.get_value()
    except FieldError as exc:
        editor.show_errors([str(exc)])
        return True
    return False


class FormView(Widget):
    """A form for a :class:`~promptantic.form.FormTarget`, validated on submit."""

    DEFAULT_CSS = """
    FormView { height: auto; }
    FormView > #pa-fields { height: auto; max-height: 70vh; }
    FormView .pa-field { margin: 0 0 1 0; }
    FormView > #pa-summary { color: $text-error; height: auto; }
    FormView > #pa-summary.-empty { display: none; }
    """

    class Submitted(Message):
        """The form validated; ``result`` is the dict or model instance."""

        def __init__(self, view: FormView, result: Any) -> None:
            super().__init__()
            self.view = view
            self.result = result

    class Cancelled(Message):
        """The form was closed without a result."""

        def __init__(self, view: FormView) -> None:
            super().__init__()
            self.view = view

    def __init__(
        self,
        target: FormTarget[Any],
        *,
        initial: Any = None,
        id: str | None = None,  # noqa: A002 (Textual widget convention)
    ) -> None:
        super().__init__(id=id)
        self.target = target
        self.root = build_form(target.form_schema())
        self.initial, self.picks = target.start(initial)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="pa-fields"):
            editor = make_editor(self.root, (), self.initial)
            editor.python_patterns = self.target.python_patterns
            editor.picks = default_picks(self.root) if self.initial is UNSET else self.picks
            yield editor
        yield Static("", id="pa-summary", classes="-empty")

    def on_mount(self) -> None:
        self.call_after_refresh(self.focus_first)

    def focus_first(self) -> None:
        """Focus the first input, so typing goes straight into the form."""
        for widget in self.query_one("#pa-fields").query("*"):
            if widget.focusable:
                widget.focus()
                return

    def _root_editor(self) -> Editor:
        return self.query_one("#pa-fields").query_children(Editor).first()

    def value(self) -> Any:
        """The value entered so far, unvalidated.

        Raises:
            FieldError: Some input can't become a value.
        """
        value = self._root_editor().get_value()
        return {} if value is UNSET else value

    def submit(self) -> None:
        """Validate; post :class:`Submitted`, or show the problems at their fields."""
        for editor in self.query(Editor):
            editor.show_errors([])
        root = self._root_editor()
        try:
            value = self.value()
        except FieldError as exc:
            _mark_field_errors(root)
            self._summary([str(exc)])
            return
        try:
            result = self.target.validate(value, root.picked())
        except FormValidationError as exc:
            placed: dict[Editor, list[str]] = {}
            unplaced: list[str] = []
            other_variant: list[str] = []
            for issue in exc.issues:
                target = root.resolve(issue.path) if issue.path else root
                if target is OTHER_VARIANT:
                    other_variant.append(issue.message)
                elif target is root:
                    unplaced.append(issue.message)
                else:
                    placed.setdefault(target, []).append(issue.message)
            if not placed and not unplaced:
                unplaced = other_variant
            for editor, messages in placed.items():
                editor.show_errors(list(dict.fromkeys(messages)))
            self._summary(list(dict.fromkeys(unplaced)) or ["Please fix the marked fields"])
            return
        self._summary([])
        self.post_message(self.Submitted(self, result))

    def cancel(self) -> None:
        self.post_message(self.Cancelled(self))

    def _summary(self, messages: list[str]) -> None:
        summary = self.query_one("#pa-summary", Static)
        summary.update(Content(plain_text("\n".join(messages))))
        summary.set_class(not messages, "-empty")


class FormPanel(Vertical):
    """A titled :class:`FormView` with Submit / Cancel buttons; only its fields scroll."""

    DEFAULT_CSS = """
    FormPanel { height: auto; max-height: 100%; overflow: hidden; }
    FormPanel > #pa-title { dock: top; text-style: bold; margin: 0 0 1 0; }
    FormPanel > FormView { max-height: 1fr; }
    FormPanel > FormView > #pa-fields { max-height: 1fr; }
    FormPanel > FormView > #pa-summary { dock: bottom; }
    FormPanel > #pa-buttons { dock: bottom; height: auto; margin: 1 0 0 0; }
    FormPanel > #pa-buttons Button { margin: 0 1 0 0; }
    """

    def __init__(self, target: FormTarget[Any], *, title: str | None, initial: Any) -> None:
        super().__init__()
        self.form = FormView(target, initial=initial)
        self.title_text = title or target.title

    def compose(self) -> ComposeResult:
        if self.title_text:
            yield Label(Content(plain_text(self.title_text)), id="pa-title")
        yield self.form
        with Horizontal(id="pa-buttons"):
            yield Button("Submit", variant="primary", id="pa-submit")
            yield Button("Cancel", id="pa-cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "pa-submit":
            self.form.submit()
        elif event.button.id == "pa-cancel":
            self.form.cancel()


class FormScreen(ModalScreen[Any]):
    """A modal form; dismisses with the validated result, or ``None`` when cancelled."""

    DEFAULT_CSS = """
    FormScreen { align: center middle; }
    FormScreen > FormPanel {
        width: 90%; max-width: 110; max-height: 90%;
        border: thick $accent; background: $surface; padding: 0 1;
    }
    """
    BINDINGS: ClassVar = [
        Binding("ctrl+s", "submit", "Submit", priority=True),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        target: FormTarget[Any] | type[Any] | Mapping[str, Any],
        *,
        title: str | None = None,
        initial: Any = None,
    ) -> None:
        super().__init__()
        self.panel = FormPanel(_as_target(target), title=title, initial=initial)

    def compose(self) -> ComposeResult:
        yield self.panel

    def action_submit(self) -> None:
        self.panel.form.submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_form_view_submitted(self, event: FormView.Submitted) -> None:
        self.dismiss(event.result)

    def on_form_view_cancelled(self, _event: FormView.Cancelled) -> None:
        self.dismiss(None)


class FormApp(App[Any]):
    """A one-form app; :meth:`run_async` returns the result (``None``: cancelled)."""

    CSS = "Screen { height: auto; overflow: hidden; } FormPanel { padding: 0 1; }"
    BINDINGS: ClassVar = [
        Binding("ctrl+s", "submit", "Submit", priority=True),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        target: FormTarget[Any],
        *,
        title: str | None = None,
        initial: Any = None,
    ) -> None:
        super().__init__()
        self.panel = FormPanel(target, title=title, initial=initial)
        self.cancelled = False
        self.submitted = False

    def compose(self) -> ComposeResult:
        yield self.panel

    def action_submit(self) -> None:
        self.panel.form.submit()

    def action_cancel(self) -> None:
        self.cancelled = True
        self.exit(None)

    async def action_quit(self) -> None:
        """Textual's quit (Ctrl+Q) cancels the form, like Escape."""
        self.action_cancel()

    def on_form_view_submitted(self, event: FormView.Submitted) -> None:
        self.submitted = True
        self.exit(event.result)

    def on_form_view_cancelled(self, _event: FormView.Cancelled) -> None:
        self.action_cancel()


def _as_target(target: FormTarget[Any] | type[Any] | Mapping[str, Any]) -> FormTarget[Any]:
    from promptantic.form import FormTarget

    return target if isinstance(target, FormTarget) else target_for(target)


async def fill_inline(
    target: FormTarget[Any] | type[Any] | Mapping[str, Any],
    *,
    title: str | None = None,
    initial: Any = None,
) -> Any:
    """Show the form below the prompt and return the validated result.

    Raises:
        FormCancelledError: The user cancelled.
        PromptanticError: The form ended with an error (Textual printed its traceback).
    """
    app = FormApp(_as_target(target), title=title, initial=initial)
    result = await app.run_async(inline=True)
    if app.cancelled:
        raise FormCancelledError
    if not app.submitted:  # run_async() returns None then
        cause = getattr(app, "_exception", None)  # Textual has no public name for it
        raise PromptanticError("The form ended without a result") from cause
    return result
