"""jsonschema's validator for schemas that may come from somebody else."""

# imported on first use on Python 3.15+, see promptantic.form.target
__lazy_modules__ = frozenset({"jsonschema"})

from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry

from promptantic.form.check import check_schema
from promptantic.form.values import matches_pattern


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from jsonschema import FormatChecker
    from jsonschema.protocols import Validator


type _Errors = Iterator[ValidationError]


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
