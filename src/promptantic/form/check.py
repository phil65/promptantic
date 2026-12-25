"""Check that a JSON Schema is usable, before a form is built from it.

Forms and jsonschema look at a schema lazily, so a mistake deep inside (a ``$ref`` to
nowhere, ``minLength: "x"``) would only show while the user fills the form, as an
exception somewhere in the UI. Not a check against the metaschema: what works in practice
passes (e.g. draft 4's ``exclusiveMinimum: true``, titles that aren't text).
"""

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from referencing import Registry
from referencing.jsonschema import DRAFT202012

from promptantic.exceptions import SchemaError


if TYPE_CHECKING:
    from collections.abc import Callable

    from referencing._core import Resolver


_MAX_EXPANSION = 10_000
"""Schemas that apply to one and the same value, with all references followed."""

_MAX_SEARCHED = 20_000
"""Schemas looked at to find those that are referred to by ``$anchor`` or ``$id``."""

_TYPES = frozenset({"string", "integer", "number", "boolean", "null", "array", "object"})


def _is_list(value: object) -> bool:
    return isinstance(value, list | tuple | set | frozenset)


def _is_names(value: Any) -> bool:
    return _is_list(value) and all(isinstance(name, str) for name in value)


def _is_types(value: Any) -> bool:
    names = value if _is_list(value) else [value]
    return all(isinstance(name, str) and name in _TYPES for name in names)


_LIMITS = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minContains",
    "maxContains",
    "minProperties",
    "maxProperties",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
)
_NAMES = ("$schema", "pattern", "$ref", "$dynamicRef", "$id", "$anchor", "$dynamicAnchor")
_KEYWORDS: dict[str, tuple[Callable[[Any], bool], str]] = {
    **dict.fromkeys(_LIMITS, (lambda value: isinstance(value, int | float), "a number")),
    **dict.fromkeys(_NAMES, (lambda value: isinstance(value, str), "a string")),
    "format": (lambda value: value is None or isinstance(value, str), "a string"),
    "multipleOf": (
        lambda value: isinstance(value, int | float) and value > 0,
        "a number greater than 0",
    ),
    "type": (_is_types, "a JSON type or a list of them"),
    "enum": (_is_list, "a list"),
    "required": (_is_names, "a list of names"),
    "dependentRequired": (
        lambda value: isinstance(value, Mapping) and all(map(_is_names, value.values())),
        "lists of names by property",
    ),
}

# keywords with schemas for the same value, and for parts of it
_SAME_VALUE = ("allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentSchemas")
_PARTS = (
    "properties",
    "patternProperties",
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "items",
    "prefixItems",
    "unevaluatedItems",
    "contains",
)
_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_MAPS = frozenset({"dependentSchemas", "properties", "patternProperties"})


def check_schema(schema: Mapping[str, Any]) -> frozenset[str]:
    """Go through every part of ``schema`` that a value can reach.

    Returns:
        The keywords used in it.

    Raises:
        SchemaError: A keyword's value has the wrong type, a reference leads nowhere (only
            those inside the schema are followed, nothing is loaded), or a part refers to
            itself for the same value.
    """
    checker = _Checker()
    _check_keywords(schema)
    try:
        root = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
        checker.todo.append((schema, root))
        while checker.todo:
            checker.expand(*checker.todo.pop())
    except RecursionError:
        raise SchemaError("The schema is nested too deeply") from None
    return frozenset(checker.keywords)


class _Checker:
    def __init__(self) -> None:
        self._anchors = 0
        self.todo: list[tuple[Any, Resolver[Any]]] = []
        self.keywords: set[str] = set()
        self._sizes: dict[int, int | None] = {}  # by id(); None: being expanded

    def expand(self, schema: Any, resolver: Resolver[Any]) -> int:
        """Check a schema with all those for the same value, and return how many these are."""
        if isinstance(schema, bool):
            return 1
        if not isinstance(schema, Mapping):
            raise SchemaError(f"Expected a schema, got {_short(schema)}")
        if id(schema) in self._sizes:
            size = self._sizes[id(schema)]
            if size is None:
                raise SchemaError(f"A schema refers only to itself: {_short(schema)}")
            return size
        self._sizes[id(schema)] = None
        self.keywords.update(key for key in schema if isinstance(key, str))
        _check_keywords(schema)
        size = 1
        try:
            resolver = resolver.in_subresource(DRAFT202012.create_resource(schema))
            for keyword in ("$ref", "$dynamicRef"):
                if keyword in schema:
                    self._count_reference(schema[keyword])
                    target = resolver.lookup(schema[keyword])
                    size += self.expand(target.contents, target.resolver)
        except SchemaError, RecursionError:
            raise
        except Exception as exc:  # referencing raises all kinds of errors for broken schemas
            where = schema.get("$ref", schema.get("$dynamicRef", schema.get("$id")))
            raise SchemaError(f"Can't resolve {_short(where)}: {_short(exc)}") from exc
        self.todo += [(part, resolver) for part in _subschemas(schema, _PARTS)]
        size += sum(self.expand(part, resolver) for part in _subschemas(schema, _SAME_VALUE))
        if size > _MAX_EXPANSION:
            raise SchemaError(f"The schema is too complex: {_short(schema)}")
        self._sizes[id(schema)] = size
        return size

    def _count_reference(self, ref: str) -> None:
        """Limit references by name: each one is searched in the whole schema."""
        self._anchors += ref != "#" and not ref.startswith("#/")
        if self._anchors * len(self._sizes) > _MAX_SEARCHED:
            raise SchemaError("The schema has too many references by name")


def _check_keywords(schema: Mapping[str, Any]) -> None:
    for keyword, (fits, expected) in _KEYWORDS.items():
        if keyword not in schema or fits(schema[keyword]):
            continue
        # draft 3 has "required": true at the property; without effect for other than objects
        if keyword == "required" and isinstance(schema[keyword], bool):
            kinds = schema.get("type", "object")
            if "object" not in (kinds if _is_list(kinds) else [kinds]):
                continue
        raise SchemaError(f"{keyword!r} has to be {expected}, not {_short(schema[keyword])}")


def _subschemas(schema: Mapping[str, Any], keywords: tuple[str, ...]) -> Iterator[Any]:
    for keyword in keywords:
        if keyword not in schema:
            continue
        value = schema[keyword]
        if keyword in _MAPS:
            if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
                raise SchemaError(f"{keyword!r} has to be schemas by name, not {_short(value)}")
            yield from value.values()
        elif keyword in _LISTS or (keyword == "items" and isinstance(value, list | tuple)):
            if not isinstance(value, list | tuple) or (not value and keyword in {"anyOf", "oneOf"}):
                raise SchemaError(f"{keyword!r} has to be a list of schemas, not {_short(value)}")
            yield from value
        elif keyword != "additionalProperties" or value is not None:  # null: as if absent
            yield value


def _short(value: object) -> str:
    text = str(value) if isinstance(value, Exception) else repr(value)
    return text if len(text) <= 80 else f"{text[:79]}…"  # noqa: PLR2004
