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


class FieldError(ValueError):
    """Input that can't become a value of the field (e.g. "abc" for a number)."""


def initial_value(node: FormNode) -> Any | Unset:
    """The value a field starts with: its default, else :data:`UNSET`."""
    return node.meta.default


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
    return min(fitting, key=lambda i: _mismatches(variants[i].node, value), default=0)


def best_fit(node: FormNode, values: list[Any]) -> Any:
    """The one of ``values`` that is closest to what ``node`` describes (the first of equals)."""
    return min(values, key=lambda value: _mismatches(node, value))


type _Mismatches = tuple[int, int, int, int]
"""Values of another kind, keys that aren't allowed, broken constraints (or missing keys),
and keys that are allowed but not declared: from most to least telling."""


def _mismatches(node: FormNode, value: Any, *, levels: int = 4) -> _Mismatches:
    """How far ``value`` is from what ``node`` describes, down to some levels of nesting.

    Limited, as recursive unions would otherwise be compared in all combinations.
    """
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
            extra = [key for key in value if key not in declared]
            if node.additional is None:
                found.append((0, len(extra), 0, 0))
            else:
                found.append((0, 0, 0, len(extra)))
                parts = [(node.additional, value[key]) for key in extra]
            parts += [(declared[key], value[key]) for key in value if key in declared]
        case UnionNode():
            found.append(min(_mismatches(v.node, value, levels=levels - 1) for v in node.variants))
    found += [_mismatches(part, item, levels=levels - 1) for part, item in parts]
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
            return value in [choice.value for choice in node.choices]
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
    if optional and (removed or node.meta.default == "" or field_errors(node, "")):
        return UNSET
    if isinstance(node, StringNode) and not node.meta.extensions.get("decimal"):
        return ""
    raise FieldError("A value is required")


def can_be_left_out(node: FormNode, *, required: bool) -> bool:
    """Whether a property can be left out, without getting a value back as its default."""
    filled_in = node.meta.extensions.get("filled-in") and node.meta.default not in ("", None)
    return not required and not filled_in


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
    if text == "" and not (isinstance(node, StringNode) and node.min_length == 0):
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


def field_errors(node: FormNode, value: Any) -> list[str]:  # noqa: PLR0911
    """What's wrong with ``value`` for this field alone (empty when it fits).

    Covers the field's own constraints (length, pattern, format, bounds, item and
    key counts, allowed choices); the full document is validated at the end.
    """
    if value is None:
        return [] if node.nullable or node.kind in ("null", "any") else ["A value is required"]
    match node:
        case StringNode():
            return _string_errors(node, value)
        case NumberNode():
            return _number_errors(node, value)
        case ChoiceNode():
            allowed = [choice.value for choice in node.choices]
            return [] if value in allowed else ["Pick one of the options"]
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


def _string_errors(node: StringNode, value: Any) -> list[str]:
    if not isinstance(value, str):
        return ["Expected text"]
    if node.meta.extensions.get("decimal"):
        return _decimal_errors(node, value)
    errors = []
    if node.min_length is not None and len(value) < node.min_length:
        errors.append(f"At least {node.min_length} character(s)")
    if node.max_length is not None and len(value) > node.max_length:
        errors.append(f"At most {node.max_length} character(s)")
    if node.pattern is not None:
        # pydantic's regex engine knows more than Python's, such as \p{L}: not checked here
        with contextlib.suppress(re.PatternError):
            if re.search(node.pattern, value) is None:
                errors.append(f"Must match {node.pattern}")
    if node.format is not None and not _formats().conforms(value, node.format):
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


def _number_errors(node: NumberNode, value: Any) -> list[str]:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ["Expected a number"]
    errors = []
    if node.integer and not float(value).is_integer():
        errors.append("Must be a whole number")
    if node.minimum is not None and value < node.minimum:
        errors.append(f"At least {node.minimum:g}")
    if node.maximum is not None and value > node.maximum:
        errors.append(f"At most {node.maximum:g}")
    if node.exclusive_minimum is not None and value <= node.exclusive_minimum:
        errors.append(f"More than {node.exclusive_minimum:g}")
    if node.exclusive_maximum is not None and value >= node.exclusive_maximum:
        errors.append(f"Less than {node.exclusive_maximum:g}")
    if node.multiple_of and not _is_multiple(value, node.multiple_of):
        errors.append(f"A multiple of {node.multiple_of:g}")
    return errors


def _is_multiple(value: float, step: float) -> bool:
    if not math.isfinite(value):  # a starting value: the final validation decides
        return True
    quotient = value / step
    return math.isclose(quotient, round(quotient), abs_tol=1e-9)
