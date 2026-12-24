"""jsonschema's validator, checking patterns the way the fields of a form do."""

# imported on first use on Python 3.15+, see promptantic.form.target
__lazy_modules__ = frozenset({"jsonschema"})

from functools import cache
import re
from typing import TYPE_CHECKING, Any

from jsonschema import ValidationError, validators

from promptantic.form.values import matches_pattern


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from jsonschema.protocols import Validator


@cache
def with_form_patterns(base: type[Validator]) -> type[Validator]:
    """``base`` with :func:`matches_pattern` for all patterns.

    jsonschema uses :mod:`re`, which raises for patterns it can't compile. Those are
    skipped here.
    """

    def pattern(
        validator: Any, pattern: str, instance: object, _schema: object
    ) -> Iterator[ValidationError]:
        if validator.is_type(instance, "string"):
            assert isinstance(instance, str)
            if matches_pattern(pattern, instance) is False:
                yield ValidationError(f"{instance!r} does not match {pattern!r}")

    def pattern_properties(
        validator: Any, patterns: Mapping[str, Any], instance: object, _schema: object
    ) -> Iterator[ValidationError]:
        if isinstance(instance, dict):
            for regex, subschema in patterns.items():
                for key, value in instance.items():
                    if matches_pattern(regex, key):
                        yield from validator.descend(value, subschema, path=key, schema_path=regex)

    def with_matched_keys(keyword: str) -> Callable[..., Iterator[ValidationError]]:
        """The check of ``keyword``, given the keys that match a pattern as declared ones."""
        check = base.VALIDATORS[keyword]

        def checked(
            validator: Any, value: object, instance: object, schema: Mapping[str, Any]
        ) -> Iterator[ValidationError]:
            patterns = schema.get("patternProperties")
            if patterns and isinstance(instance, dict):
                matched = {
                    key: True
                    for key in instance
                    if any(matches_pattern(regex, key) is not False for regex in patterns)
                }
                rest = {k: v for k, v in schema.items() if k != "patternProperties"}
                schema = {**rest, "properties": {**schema.get("properties", {}), **matched}}
            try:
                yield from check(validator, value, instance, schema)
            except re.PatternError:  # patterns in subschemas (unevaluatedProperties)
                return

        return checked

    return validators.extend(
        base,
        {
            "pattern": pattern,
            "patternProperties": pattern_properties,
            "additionalProperties": with_matched_keys("additionalProperties"),
            "unevaluatedProperties": with_matched_keys("unevaluatedProperties"),
        },
    )
