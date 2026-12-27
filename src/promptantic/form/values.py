"""Turning input into values, and checking a single field while it's being filled.

The whole value is validated at the end (:mod:`promptantic.form.target`); these
checks are what a renderer shows next to a field as the user types.
"""

# jsonschema (~20 ms, 30+ modules besides referencing) is only needed when a format is
# checked: imported on first use on Python 3.15+ (PEP 810), a no-op before
__lazy_modules__ = frozenset({"jsonschema"})

import contextlib
import datetime as dt
from decimal import Decimal, InvalidOperation
from functools import cache
import json
import math
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jsonschema import FormatChecker
from pydantic_core import SchemaError, SchemaValidator, core_schema

from promptantic.form.nodes import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    ChoiceNode,
    NullNode,
    NumberNode,
    ObjectNode,
    StringNode,
    TupleNode,
    UnionNode,
)


if TYPE_CHECKING:
    from collections.abc import Callable

    from promptantic.form.nodes import FormNode, Unset


_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")

_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)")
"""What pydantic reads as a Unix timestamp instead of a date (``20261126``: in 1970)."""


def _is_datetime(value: object) -> bool:
    if isinstance(value, str):
        if _NUMBER.fullmatch(value):
            return False
        dt.datetime.fromisoformat(value)  # raises ValueError
    return True


def _is_time(value: object) -> bool:
    if isinstance(value, str):
        dt.time.fromisoformat(value)  # raises ValueError
    return True


def _is_uri(value: object) -> bool:
    if not isinstance(value, str):
        return True
    scheme = urlsplit(value).scheme  # raises ValueError (e.g. a bad IPv6 host)
    return _SCHEME.fullmatch(scheme) is not None and not any(c.isspace() for c in value)


_LENIENT: dict[str, Any] = {
    "date-time": (_is_datetime, ValueError),
    "time": (_is_time, ValueError),
    "uri": (_is_uri, ValueError),
}


def format_checker(*, lenient: bool) -> FormatChecker:
    """The format checks of jsonschema, plus ``date-time``, ``time`` and ``uri`` checks.

    jsonschema checks ``date-time`` and ``uri`` only when its optional format extras
    are installed, so without them any text passed. With them, ``date-time`` and
    ``time`` need a UTC offset, which pydantic doesn't (nor does jsonschema's ``time``
    without them accept ``10:00``).

    Args:
        lenient: Use the lenient checks (ISO 8601 as Python parses it, a URI with a
            scheme) even where jsonschema has its own: for the checks while typing,
            which must not reject what the final validation accepts. Otherwise they
            only fill in where jsonschema has no check.
    """
    checker = FormatChecker()
    for name, (check, raises) in _LENIENT.items():
        if lenient or name not in checker.checkers:
            checker.checks(name, raises=raises)(check)
    return checker


@cache
def _formats() -> FormatChecker:
    """The checker for the checks while typing (built on first use)."""
    return format_checker(lenient=True)


_CONTROL_CHARACTERS = {
    code: "\ufffd" for code in (*range(0x20), *range(0x7F, 0xA0)) if chr(code) not in "\t\n"
}


def plain_text(value: object) -> str:
    """Schema text, a value or a message as text that's safe to show in a terminal.

    Control characters become U+FFFD: neither Textual nor ``print`` filters them, and the
    terminal would act on an escape sequence in a description instead of showing it.
    """
    return str(value).replace("\r\n", "\n").translate(_CONTROL_CHARACTERS)


@cache
def _pattern_check(pattern: str, *, python: bool) -> Callable[[str], object] | None:
    try:
        validator = SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        pass
    else:
        return validator.isinstance_python
    if not python:
        return None
    try:
        return re.compile(pattern).search
    except re.PatternError, OverflowError, RecursionError:
        return None


def matches_pattern(pattern: str, value: str, *, python: bool = False) -> bool | None:
    r"""Whether ``value`` matches a schema's ``pattern`` (anywhere, like ``re.search``).

    Checked with pydantic's regex engine: it knows ``\p{L}`` and takes linear time for any
    pattern, while :mod:`re` can take minutes for ``^(a+)+$``. ``None`` if that engine can't
    compile the pattern (e.g. look-around, backreferences): it isn't checked then.

    Args:
        pattern: The pattern (JSON Schema's are ECMA-262).
        value: The text to look at.
        python: Use :mod:`re` for what the engine doesn't have. Only for patterns that can
            be trusted to come to an end, i.e. from the user's own code.
    """
    check = _pattern_check(pattern, python=python)
    return None if check is None else bool(check(value))


class FieldError(ValueError):
    """Input that can't become a value of the field (e.g. "abc" for a number)."""


def initial_value(node: FormNode) -> Any | Unset:
    """The value a field starts with: its default, else :data:`UNSET`."""
    return node.meta.default


def same_json(a: Any, b: Any) -> bool:
    """Whether two values are the same JSON: ``true`` isn't ``1``, as it is in Python."""
    match a, b:
        case list(), list():
            return len(a) == len(b) and all(map(same_json, a, b, strict=True))
        case dict(), dict():
            return a.keys() == b.keys() and all(same_json(a[key], b[key]) for key in a)
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def choice_index(node: ChoiceNode, value: Any) -> int | None:
    """Which of the node's choices ``value`` is; ``None`` if it's none of them."""
    return next((i for i, c in enumerate(node.choices) if same_json(c.value, value)), None)


def variant_index(node: UnionNode, value: Any) -> int | None:
    """The variant a starting value belongs to; ``None`` for no variant (``null``).

    By the discriminator's tag, else the variant whose kind fits the value (``5`` in
    ``str | int`` is the integer one) with the fewest mismatches inside, such as keys it
    doesn't have. The first one if several are equal, or none fits.
    """
    variants = node.variants
    if not variants or (value is None and node.nullable):
        return None
    if value is UNSET:
        return 0
    if node.discriminator and isinstance(value, dict):
        tag = value.get(node.discriminator)
        for i, variant in enumerate(variants):
            if variant.label == tag:
                return i
    fitting = [i for i, variant in enumerate(variants) if _fits(variant.node, value)]
    share = max(_MAX_COMPARED // len(variants), 20)
    return min(fitting, key=lambda i: _mismatches(variants[i].node, value, left=[share]), default=0)


def best_fit(node: FormNode, values: list[Any]) -> Any:
    """The one of ``values`` that is closest to what ``node`` describes (the first of equals).

    Without a limit, as the values are from an instance of the user's own class.
    """
    return min(values, key=lambda value: _mismatches(node, value, left=[10**9]))


type _Mismatches = tuple[int, int, int, int]
"""Values of another kind, keys that aren't allowed, broken constraints (or missing keys),
and keys that are allowed but not declared: from most to least telling."""


_MAX_COMPARED = 5000
"""Nodes compared with a starting value, to find the variant it belongs to."""
_NOT_COMPARED = (1_000_000, 0, 0, 0)


def _mismatches(node: FormNode, value: Any, *, levels: int = 4, left: list[int]) -> _Mismatches:
    """How far ``value`` is from what ``node`` describes, down to some levels of nesting.

    Limited, as recursive unions would otherwise be compared in all combinations
    (``left``: how many nodes may be compared, counted down).
    """
    left[0] -= len(node.variants) if isinstance(node, UnionNode) else 1
    if left[0] < 0:
        return _NOT_COMPARED
    if value is None and node.nullable:
        return (0, 0, 0, 0)
    if not _fits(node, value):
        return (1, 0, 0, 0)
    found: list[_Mismatches] = [(0, 0, len(field_errors(node, value)), 0)]
    parts: list[tuple[FormNode, Any]] = []
    match node:
        case _ if levels == 0:
            pass
        case ArrayNode():
            parts = [(node.items, item) for item in value]
        case TupleNode():
            parts = list(zip(node.positions, value, strict=False))
            extra = value[len(node.positions) :]
            if extra:
                if node.rest is not None:
                    parts += [(node.rest, item) for item in extra]
                elif not node.allow_extra:
                    found.append((0, 0, len(extra), 0))
            if len(value) < len(node.positions):
                found.append((0, 0, len(node.positions) - len(value), 0))
        case ObjectNode():
            declared = {prop.name: prop.node for prop in node.properties}
            extra = [(node.value_node(key), value[key]) for key in value if key not in declared]
            parts = [(part, item) for part, item in extra if part is not None]
            found.append((0, len(extra) - len(parts), 0, len(parts)))
            parts += [(declared[key], value[key]) for key in value if key in declared]
        case UnionNode():
            found.append(
                min(_mismatches(v.node, value, levels=levels - 1, left=left) for v in node.variants)
            )
    found += [_mismatches(part, item, levels=levels - 1, left=left) for part, item in parts]
    kinds, keys, errors, undeclared = map(sum, zip(*found, strict=True))
    return kinds, keys, errors, undeclared


def _fits(node: FormNode, value: Any) -> bool:  # noqa: PLR0911
    """Whether ``value`` is of the node's kind (its constraints aside)."""
    match node:
        case StringNode():
            return isinstance(value, str)
        case NumberNode(integer=True):
            return isinstance(value, int) and not isinstance(value, bool)
        case NumberNode():
            return isinstance(value, int | float) and not isinstance(value, bool)
        case BooleanNode():
            return isinstance(value, bool)
        case NullNode():
            return value is None
        case ChoiceNode():
            return choice_index(node, value) is not None
        case ArrayNode() | TupleNode():
            return isinstance(value, list)
        case ObjectNode():
            return isinstance(value, dict)
        case UnionNode():
            return any(_fits(variant.node, value) for variant in node.variants)
        case _:
            return True


def format_text(node: StringNode | NumberNode | AnyNode, value: Any) -> str:
    """Format a starting value for display in a text input (``""`` when empty)."""
    if value is UNSET:
        return ""
    if isinstance(node, AnyNode):
        return json.dumps(value)
    if isinstance(node, StringNode):
        is_json = node.content_media_type == "application/json"
        if value is None:
            return "null" if is_json and not node.nullable else ""
        if is_json and not (isinstance(value, str) and _is_json(value)):
            return json.dumps(value)
    return "" if value is None else str(value)


def empty_value(node: StringNode | NumberNode | AnyNode, initial: Any, *, optional: bool) -> Any:
    """The value of a field that is empty, but had the starting value ``initial``.

    Args:
        node: The field.
        initial: Its starting value.
        optional: The field can be left out, without getting a default back.

    Raises:
        FieldError: The field needs a value, and empty text isn't one.
    """
    removed = format_text(node, initial) != ""
    if not removed and initial != "":
        return UNSET
    # pydantic fills in its default "", without a look at whether it's valid
    is_default = node.meta.default == "" and node.meta.extensions.get("filled-in") is True
    if optional and (removed or is_default or field_errors(node, "")):
        return UNSET
    if isinstance(node, StringNode) and not node.meta.extensions.get("decimal"):
        return ""
    raise FieldError("A value is required")


def no_value(node: FormNode, *, optional: bool) -> Unset | None:
    """What a field is while nothing is entered in it.

    Args:
        node: The field.
        optional: It doesn't have to be there, and has no starting value.
    """
    return None if node.nullable and not optional else UNSET


def empty_collection(
    node: ArrayNode | ObjectNode, initial: Any, *, optional: bool, can_leave_out: bool
) -> list[Any] | dict[str, Any] | Unset | None:
    """The value of a list or map without entries.

    Args:
        node: The list or map.
        initial: Its starting value.
        optional: See :func:`no_value`.
        can_leave_out: See :func:`can_be_left_out`.
    """
    if (initial is UNSET or initial is None) and (optional or node.nullable):
        return no_value(node, optional=optional)
    if can_leave_out and (
        node.min_items if isinstance(node, ArrayNode) else node.min_properties
    ):  # an empty one would be an error
        return UNSET
    return [] if isinstance(node, ArrayNode) else {}


def _starts_as_empty_text(node: StringNode | NumberNode | AnyNode, initial: Any) -> bool:
    """Whether a nullable field started with ``""``, which looks the same as ``null``.

    It's kept as long as the field is empty, if it's a value the field can have.
    """
    return (
        isinstance(node, StringNode)
        and initial == ""
        and format_text(node, initial) == ""
        and not field_errors(node, initial)
    )


def text_value(
    node: StringNode | NumberNode | AnyNode,
    text: str,
    initial: Any,
    *,
    optional: bool,
    can_leave_out: bool,
) -> Any | Unset:
    """The value of a text input: of what was typed, or what an empty one stands for.

    Args:
        node: The field.
        text: What's in the input.
        initial: The field's starting value.
        optional: See :func:`no_value`.
        can_leave_out: See :func:`can_be_left_out`.

    Raises:
        FieldError: See :func:`parse_text` and :func:`empty_value`.
    """
    if (
        isinstance(node, NumberNode)
        and isinstance(initial, float)
        and not math.isfinite(initial)
        and text == format_text(node, initial)
    ):
        return initial
    if text == "":
        if optional or (node.nullable and not _starts_as_empty_text(node, initial)):
            return no_value(node, optional=optional)
        value = empty_value(node, initial, optional=can_leave_out)
        if value is not UNSET:
            return value
    return parse_text(node, text)


def can_be_left_out(node: FormNode, *, required: bool) -> bool:
    """Whether a property can be left out, without getting a value back as its default."""
    filled_in = node.meta.extensions.get("filled-in")
    if filled_in is True and node.meta.default in ("", None):  # the same as leaving it out
        filled_in = False
    return not required and not filled_in


def variant_needs_value(variant: FormNode, *, can_leave_out: bool) -> bool:
    """Whether a variant that was picked in an optional union has a value in any case.

    There's no question whether to fill it in. Only an input can still stay empty, unless
    empty text (or ``null``, if the union would get its default back) is a value, too.

    Args:
        variant: The variant's node.
        can_leave_out: See :func:`can_be_left_out`, for the union.
    """
    match variant:
        case StringNode(min_length=0) if not field_errors(variant, ""):
            return True
        case StringNode() | NumberNode() | AnyNode() | ChoiceNode() | UnionNode():
            return variant.nullable and not can_leave_out
        case _:
            return True


def key_error(node: ObjectNode, key: str) -> str | None:
    """Why ``key`` can't be one of the object's free keys (``None``: it can)."""
    if node.value_node(key) is not None:
        return None
    if node.key_patterns and not any(matches_pattern(p, key) for p in node.key_patterns):
        return f"The key must match {' or '.join(node.key_patterns)}"
    return "This key isn't allowed"


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def parse_text(node: StringNode | NumberNode | AnyNode, text: str) -> Any | Unset:
    """The value typed ``text`` stands for; :data:`UNSET` for empty input.

    Raises:
        FieldError: ``text`` isn't a number (number fields) or JSON (free fields), or is
            a number (date fields).
    """
    if text == "" and (
        node.nullable or not (isinstance(node, StringNode) and node.min_length == 0)
    ):
        return UNSET
    match node:
        case StringNode():
            if node.format in ("date", "date-time") and _NUMBER.fullmatch(text):
                msg = f"Not a valid {node.format}"
                raise FieldError(msg)
            if node.meta.extensions.get("decimal"):  # kept as text, so it isn't rounded
                return text.strip().replace("_", "")
            return text
        case NumberNode(integer=True):
            try:
                return int(text.strip().replace("_", ""))
            except ValueError:
                msg = "Enter a whole number"
                raise FieldError(msg) from None
        case NumberNode():
            try:
                number = float(text.strip().replace("_", ""))
            except ValueError:
                msg = "Enter a number"
                raise FieldError(msg) from None
            if not math.isfinite(number):
                msg = "Enter a finite number"
                raise FieldError(msg)
            return int(number) if number.is_integer() and "." not in text else number
        case AnyNode():
            try:
                return json.loads(text)
            except json.JSONDecodeError as exc:
                msg = f"Enter JSON ({exc.msg})"
                raise FieldError(msg) from None


def field_errors(node: FormNode, value: Any, *, python_patterns: bool = False) -> list[str]:  # noqa: PLR0911
    """What's wrong with ``value`` for this field alone (empty when it fits).

    Covers the field's own constraints (length, pattern, format, bounds, item and
    key counts, allowed choices); the full document is validated at the end.

    Args:
        node: The field.
        value: Its value.
        python_patterns: See :attr:`FormTarget.python_patterns`.
    """
    if value is None:
        return [] if node.nullable or node.kind in ("null", "any") else ["A value is required"]
    match node:
        case StringNode():
            return _string_errors(node, value, python_patterns)
        case NumberNode():
            return _number_errors(node, value)
        case ChoiceNode():
            return ["Pick one of the options"] if choice_index(node, value) is None else []
        case ArrayNode():
            if not isinstance(value, list):
                return ["Expected a list"]
            errors = []
            if node.min_items is not None and len(value) < node.min_items:
                errors.append(f"At least {node.min_items} item(s)")
            if node.max_items is not None and len(value) > node.max_items:
                errors.append(f"At most {node.max_items} item(s)")
            if node.unique and len({json.dumps(item, sort_keys=True) for item in value}) < len(
                value
            ):
                errors.append("Items must be unique")
            return errors
        case ObjectNode():
            if not isinstance(value, dict):
                return ["Expected an object"]
            errors = [
                f"{prop.label} is required"
                for prop in node.properties
                if prop.required and prop.name not in value
            ]
            if node.min_properties is not None and len(value) < node.min_properties:
                errors.append(f"At least {node.min_properties} entries")
            if node.max_properties is not None and len(value) > node.max_properties:
                errors.append(f"At most {node.max_properties} entries")
            return errors
        case _:
            return []


def _string_errors(node: StringNode, value: Any, python_patterns: bool) -> list[str]:
    if not isinstance(value, str):
        return ["Expected text"]
    if node.meta.extensions.get("decimal"):
        return _decimal_errors(node, value)
    errors = []
    if node.min_length is not None and len(value) < node.min_length:
        errors.append(f"At least {node.min_length} character(s)")
    if node.max_length is not None and len(value) > node.max_length:
        errors.append(f"At most {node.max_length} character(s)")
    if node.pattern is not None and (
        matches_pattern(node.pattern, value, python=python_patterns) is False
    ):
        errors.append(f"Must match {node.pattern}")
    if node.format is not None and not _conforms(value, node.format):
        errors.append(f"Not a valid {node.format}")
    return errors


def _decimal_errors(node: StringNode, text: str) -> list[str]:
    """Like :func:`_number_errors`, for a number that is kept as text."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        return ["Enter a number"]
    with contextlib.suppress(re.PatternError):
        if node.pattern is not None and re.search(node.pattern, text) is None:
            return ["Too many digits" if value.is_finite() else "Enter a finite number"]
    if value.is_nan():
        return []
    bounds = _decimal_limits(node)
    errors = []
    if "ge" in bounds and value < bounds["ge"]:
        errors.append(f"At least {bounds['ge']}")
    if "le" in bounds and value > bounds["le"]:
        errors.append(f"At most {bounds['le']}")
    if "gt" in bounds and value <= bounds["gt"]:
        errors.append(f"More than {bounds['gt']}")
    if "lt" in bounds and value >= bounds["lt"]:
        errors.append(f"Less than {bounds['lt']}")
    with contextlib.suppress(ArithmeticError):  # too large for a remainder
        if "multiple_of" in bounds and value % bounds["multiple_of"]:
            errors.append(f"A multiple of {bounds['multiple_of']}")
    return errors


def _decimal_limits(node: StringNode) -> dict[str, Decimal]:
    """The usable limits; any schema can have the ``x-decimal-limits`` key."""
    limits = node.meta.extensions.get("decimal-limits")
    bounds: dict[str, Decimal] = {}
    for key, limit in limits.items() if isinstance(limits, dict) else ():
        with contextlib.suppress(InvalidOperation):
            bounds[key] = Decimal(str(limit))
    return {key: bound for key, bound in bounds.items() if not bound.is_nan()}


def _conforms(value: str, format_: str) -> bool:
    try:
        return _formats().conforms(value, format_)
    except RecursionError, OverflowError:  # `regex`: a pattern `re` can't compile
        return False


def _number_errors(node: NumberNode, value: Any) -> list[str]:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ["Expected a number"]
    errors = []
    if node.integer and isinstance(value, float) and not value.is_integer():
        errors.append("Must be a whole number")
    if node.minimum is not None and value < node.minimum:
        errors.append(f"At least {_number(node.minimum)}")
    if node.maximum is not None and value > node.maximum:
        errors.append(f"At most {_number(node.maximum)}")
    if node.exclusive_minimum is not None and value <= node.exclusive_minimum:
        errors.append(f"More than {_number(node.exclusive_minimum)}")
    if node.exclusive_maximum is not None and value >= node.exclusive_maximum:
        errors.append(f"Less than {_number(node.exclusive_maximum)}")
    if node.multiple_of and not _is_multiple(value, node.multiple_of):
        errors.append(f"A multiple of {_number(node.multiple_of)}")
    return errors


def _number(value: float) -> str:
    try:
        return f"{value:g}"
    except OverflowError:  # an integer too large for a float
        return str(value)


def _is_multiple(value: float, step: float) -> bool:
    try:
        quotient = value / step
        return math.isclose(quotient, round(quotient), abs_tol=1e-9)
    except OverflowError, ValueError:  # too large for a float, or NaN: left to the final validation
        return True
