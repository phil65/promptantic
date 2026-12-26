"""jsonschema's validator for schemas that may come from somebody else."""

# imported on first use on Python 3.15+, see promptantic.form.target
__lazy_modules__ = frozenset({"jsonschema"})

from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry

from promptantic.exceptions import SchemaError
from promptantic.form.check import check_schema
from promptantic.form.values import matches_pattern


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    from jsonschema import FormatChecker
    from jsonschema.protocols import Validator


type _Errors = Iterator[ValidationError]

_MAX_CHECKS = 200_000
"""Keywords that are checked for one value: a few seconds. A short schema can ask for years,
e.g. with ``allOf: [{items: A}, {items: A}]`` as ``A``, or with nested ``unevaluatedItems``."""


def schema_validator(
    base: type[Validator], schema: Mapping[str, Any], checker: FormatChecker
) -> Validator:
    """The validator for ``schema``, from the one of its draft (``base``).

    Other than jsonschema's own, it never loads a ``$ref`` from elsewhere, and checks
    patterns with :func:`matches_pattern`, as :mod:`re` raises for some and takes minutes
    for others. Patterns that can't be checked that way are skipped, and so is
    ``unevaluatedProperties`` in a schema with ``patternProperties``.

    Raises:
        SchemaError: The schema isn't usable (see :func:`check_schema`).
    """
    checks = {
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
        "additionalProperties": _additional_properties,
        "items": _items,
    }
    if "patternProperties" in check_schema(schema):
        checks["unevaluatedProperties"] = _unchecked
    cls = validators.extend(base, checks)
    return cls(schema, registry=Registry(), format_checker=checker)


def find_errors(
    validator: Validator, value: object, checker: FormatChecker
) -> list[ValidationError]:
    """Every error in ``value``, with messages that don't quote a secret.

    A value is a secret if any schema that applies to it says so (``writeOnly`` or ``format:
    password``), also one of an ``if`` / ``then`` or a second ``patternProperties`` entry,
    which the form doesn't know about.

    Raises:
        SchemaError: It would take too long.
    """
    secrets: list[object] = []
    checks = 0

    def counted(check: Callable[..., Any]) -> Callable[..., Any]:
        def counting(*args: Any) -> Any:
            nonlocal checks
            checks += 1
            if checks > _MAX_CHECKS:
                raise SchemaError("The schema is too complex for this value")
            return check(*args)

        return counting

    def write_only(_validator: Any, flag: object, instance: object, _schema: object) -> _Errors:
        if flag is True:
            secrets.extend(_values_in(instance))
        yield from ()

    def format_(validator: Any, name: object, instance: object, schema: Any) -> _Errors:
        if name == "password":
            secrets.extend(_values_in(instance))
        yield from Draft202012Validator.VALIDATORS["format"](validator, name, instance, schema)

    # not checks but notes: a validator sees each value together with the schemas for it
    noted = {"writeOnly": write_only, "format": format_}
    keywords = {**type(validator).VALIDATORS, **noted}
    noting = validators.extend(type(validator), {k: counted(v) for k, v in keywords.items()})
    noting_validator = noting(validator.schema, registry=Registry(), format_checker=checker)
    errors = list(noting_validator.iter_errors(value))
    for error in errors:
        # an object or list is never quoted (see target._issues_of)
        if isinstance(error.instance, dict | list) or error.instance in secrets:
            error.message = _without_value(error)
    return errors


def _values_in(value: object) -> list[object]:
    """``value`` and what it contains; empty text gives nothing away."""
    parts: Iterable[object] = ()
    if isinstance(value, dict):
        parts = value.values()
    elif isinstance(value, list):
        parts = value
    return [*([] if value in ("", None) else [value]), *(v for p in parts for v in _values_in(p))]


def _without_value(error: ValidationError) -> str:
    value = repr(error.instance)
    if error.message.startswith(value):  # "'abc' is too short"
        return f"The value{error.message.removeprefix(value)}"
    if error.validator in ("items", "prefixItems", "unevaluatedItems"):  # these quote the items
        return "Items that aren't allowed"
    # the others name keys or limits only, except for the schema ``false``
    return error.message if error.validator else "No value is allowed"


def _pattern(validator: Any, pattern: str, instance: object, _schema: object) -> _Errors:
    if isinstance(instance, str) and matches_pattern(pattern, instance) is False:
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(
    validator: Any, patterns: Mapping[str, Any], instance: object, _schema: object
) -> _Errors:
    if isinstance(instance, dict):
        for regex, subschema in patterns.items():
            for key, value in instance.items():
                if matches_pattern(regex, key):
                    yield from validator.descend(value, subschema, path=key, schema_path=regex)


def _additional_properties(
    validator: Any, value: object, instance: object, schema: Mapping[str, Any]
) -> _Errors:
    if value is None:
        return
    patterns = schema.get("patternProperties")
    if patterns and isinstance(instance, dict):  # as if the keys that match were declared
        matched = {
            key: True
            for key in instance
            if any(matches_pattern(regex, key) is not False for regex in patterns)
        }
        rest = {k: v for k, v in schema.items() if k != "patternProperties"}
        schema = {**rest, "properties": {**schema.get("properties", {}), **matched}}
    check = Draft202012Validator.VALIDATORS["additionalProperties"]
    yield from check(validator, value, instance, schema)


def _items(validator: Any, value: Any, instance: object, schema: Mapping[str, Any]) -> _Errors:
    # a list was a tuple's positions before 2020-12: the form takes it that way too
    keyword = "prefixItems" if isinstance(value, list | tuple) else "items"
    yield from Draft202012Validator.VALIDATORS[keyword](validator, value, instance, schema)


def _unchecked(_validator: Any, _value: object, _instance: object, _schema: object) -> _Errors:
    yield from ()
