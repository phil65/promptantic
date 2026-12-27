"""Build the form tree (:mod:`promptantic.form.nodes`) from a JSON Schema.

Covers JSON Schema 2020-12 as far as a form can use it: ``$ref`` (``$defs``,
JSON pointers, ``$anchor``, ``$id`` scopes, via :mod:`referencing`), ``allOf``
(merged), ``anyOf`` / ``oneOf`` (unions, or choices when every variant is a
constant), ``enum`` / ``const``, type lists, ``prefixItems`` (tuples),
``additionalProperties`` / ``patternProperties`` (free keys), and the ways
schemas say "or null" (``type: [..., "null"]``, a ``null`` variant, OpenAPI's
``nullable``). Keywords a form can't use (``if``/``then``/``else``, ``not``,
``contains``, ``dependentSchemas``) are left to validation.
"""

from collections.abc import Mapping
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, Any, cast

from schemez.jsonschema_utils import (
    JsonSchema,
    SchemaError as UnusableSchemaError,
    const_value,
    create_resolver,
    is_null_schema,
    merge_schemas,
    normalize_schema,
    schema_types,
)

from promptantic.exceptions import SchemaError
from promptantic.form.nodes import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    Choice,
    ChoiceNode,
    Meta,
    NullNode,
    NumberNode,
    ObjectNode,
    Property,
    StringNode,
    TupleNode,
    UnionNode,
    Variant,
)
from promptantic.form.values import matches_pattern


if TYPE_CHECKING:
    from collections.abc import Callable

    from referencing._core import Resolver

    from promptantic.form.nodes import FormNode


__all__ = ["SchemaError", "build_form"]

_STRING_KEYS = frozenset({"minLength", "maxLength", "pattern", "format", "contentMediaType"})
_NUMBER_KEYS = frozenset({
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
})
_OBJECT_KEYS = frozenset({"properties", "additionalProperties", "patternProperties", "required"})
_ARRAY_KEYS = frozenset({"items", "prefixItems", "minItems", "maxItems", "uniqueItems"})
# Keywords that describe the value itself (kept when a schema is split into variants)
_ANNOTATIONS = frozenset({
    "title",
    "description",
    "default",
    "examples",
    "readOnly",
    "writeOnly",
    "deprecated",
})


def build_form(schema: JsonSchema) -> FormNode:
    """The form tree for ``schema`` (nested parts are built on first access).

    A nested part that can't be built becomes an :class:`AnyNode` (entered as JSON).

    Raises:
        SchemaError: The schema (or a ``$ref`` in it) can't be resolved.
    """
    try:
        return _node(schema, create_resolver(schema))
    except (UnusableSchemaError, RecursionError) as exc:
        raise SchemaError(str(exc)) from exc


# --- nodes ---------------------------------------------------------------------------


def _meta(schema: Mapping[str, Any]) -> Meta:
    examples = schema.get("examples")
    return Meta(
        title=_text(schema.get("title")),
        description=_text(schema.get("description")),
        default=schema.get("default", UNSET),
        examples=tuple(examples) if isinstance(examples, list | tuple) else (),
        # readOnly, or promptantic's skip_prompt (json_schema_extra): don't ask, keep the default
        read_only=bool(schema.get("readOnly", False) or schema.get("skip_prompt", False)),
        write_only=bool(schema.get("writeOnly", False)),
        deprecated=bool(schema.get("deprecated", False)),
        extensions={
            key.removeprefix("x-"): value for key, value in schema.items() if key.startswith("x-")
        },
    )


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _members(schema: Mapping[str, Any], count: int) -> list[int | None]:
    """The numbers of the Python objects behind ``enum`` / ``const`` (see :class:`Choice`)."""
    members = schema.get("x-members")
    return members if isinstance(members, list) and len(members) == count else [None] * count


def _label(value: Any) -> str:
    return value if isinstance(value, str) else repr(value)


_MAX_MERGED = 1000
"""Schemas merged for one node. Two that both have the same property give an ``allOf`` of
them for it: twice as many at every level, if the schema contains itself."""


def _node(schema: JsonSchema, resolver: Resolver[Any]) -> FormNode:
    todo = [schema]
    for _ in range(_MAX_MERGED):
        if not todo:
            break
        part = todo.pop()
        todo += part.get("allOf", ()) if isinstance(part, Mapping) else ()
    else:
        raise UnusableSchemaError("Too many schemas for one value")
    resolved, resolver = normalize_schema(schema, resolver)
    return _node_from(resolved, resolver)


def _part(
    schema: JsonSchema,
    resolver: Resolver[Any],
    build: Callable[[Any, Resolver[Any]], FormNode] = _node,
) -> FormNode:
    """The node of a nested part: free JSON if it can't be built.

    Nested parts are built while the form is shown, too late for an exception.
    """
    try:
        return build(schema, resolver)
    except UnusableSchemaError, RecursionError:
        return AnyNode(meta=_meta(schema if isinstance(schema, Mapping) else {}))


def _node_from(s: dict[str, Any], resolver: Resolver[Any]) -> FormNode:  # noqa: PLR0911
    meta = _meta(s)
    types, nullable = schema_types(s)

    if "const" in s:
        if s["const"] is None:
            return NullNode(meta=meta)
        choice = Choice(s["const"], _label(s["const"]), *_members(s, 1))
        return ChoiceNode(meta=meta, nullable=nullable, choices=(choice,))

    if isinstance(enum := s.get("enum"), list):
        values = [value for value in enum if value is not None]
        names = s.get("x-enumNames") or s.get("enumNames")
        labels = (
            [str(name) for name in names]
            if isinstance(names, list) and len(names) == len(enum)
            else [_label(value) for value in enum]
        )
        label_of = dict(zip([repr(v) for v in enum], labels, strict=True))
        return ChoiceNode(
            meta=meta,
            nullable=nullable or len(values) < len(enum),
            choices=tuple(
                Choice(value, label_of[repr(value)], member)
                for value, member in zip(enum, _members(s, len(enum)), strict=True)
                if value is not None
            ),
        )

    for keyword in ("oneOf", "anyOf"):
        if isinstance(alternatives := s.get(keyword), list):
            return _alternatives(s, keyword, alternatives, meta, nullable, resolver)

    if is_null_schema(s):
        return NullNode(meta=meta)

    if len(types) > 1:
        return _type_union(s, types, meta, nullable, resolver)

    kind = types[0] if types else _infer_type(s)
    return _typed(kind, s, meta, nullable, resolver)


def _infer_type(s: Mapping[str, Any]) -> str | None:
    keys = s.keys()
    if keys & _OBJECT_KEYS:
        return "object"
    if keys & _ARRAY_KEYS:
        return "array"
    if keys & _STRING_KEYS:
        return "string"
    if keys & _NUMBER_KEYS:
        return "number"
    return None


def _typed(  # noqa: PLR0911
    kind: str | None,
    s: dict[str, Any],
    meta: Meta,
    nullable: bool,
    resolver: Resolver[Any],
) -> FormNode:
    match kind:
        case "string":
            return StringNode(
                meta=meta,
                nullable=nullable,
                format=s.get("format"),
                min_length=s.get("minLength"),
                max_length=s.get("maxLength"),
                pattern=s.get("pattern"),
                content_media_type=s.get("contentMediaType"),
            )
        case "integer" | "number":
            return NumberNode(
                meta=meta,
                nullable=nullable,
                integer=kind == "integer",
                minimum=s.get("minimum"),
                maximum=s.get("maximum"),
                exclusive_minimum=_exclusive(s, "exclusiveMinimum", "minimum"),
                exclusive_maximum=_exclusive(s, "exclusiveMaximum", "maximum"),
                multiple_of=s.get("multipleOf"),
            )
        case "boolean":
            return BooleanNode(meta=meta, nullable=nullable)
        case "null":
            return NullNode(meta=meta)
        case "array":
            return _array(s, meta, nullable, resolver)
        case "object":
            return _object(s, meta, nullable, resolver)
        case _:
            return AnyNode(meta=meta, nullable=nullable)


def _exclusive(s: Mapping[str, Any], keyword: str, legacy_bound: str) -> float | None:
    """2020-12 exclusive bounds are numbers; draft 4 used booleans next to min/max."""
    match s.get(keyword):
        case bool(flag):
            return s.get(legacy_bound) if flag else None
        case int() | float() as bound:
            return bound
        case _:
            return None


def _tuple(
    positions: list[JsonSchema],
    extra: Any,
    s: dict[str, Any],
    meta: Meta,
    nullable: bool,
    resolver: Resolver[Any],
) -> TupleNode:
    min_items = s.get("minItems")
    max_items = s.get("maxItems")
    match extra:
        case Mapping():
            rest_schema: JsonSchema | None = cast("JsonSchema", extra)
            allow_extra = True
        case True:
            rest_schema = True
            allow_extra = True
        case False:
            rest_schema = None
            allow_extra = False
        case _:  # absent: extra items are allowed unless maxItems caps the tuple
            # asked for only if minItems needs them, otherwise just kept
            rest_schema = True if (min_items or 0) > len(positions) else None
            allow_extra = max_items is None or max_items > len(positions)
    return TupleNode(
        meta=meta,
        nullable=nullable,
        build_positions=lambda: tuple(_part(p, resolver) for p in positions),
        build_rest=(lambda: _part(rest_schema, resolver)) if rest_schema is not None else None,
        allow_extra=allow_extra,
        min_items=min_items,
        max_items=max_items,
    )


def _array(
    s: dict[str, Any], meta: Meta, nullable: bool, resolver: Resolver[Any]
) -> ArrayNode | TupleNode:
    if isinstance(prefix := s.get("prefixItems"), list):
        return _tuple(list(prefix), s.get("items", UNSET), s, meta, nullable, resolver)
    items = s.get("items", True)
    if isinstance(items, list):  # draft 4-7 tuple form
        return _tuple(list(items), s.get("additionalItems", UNSET), s, meta, nullable, resolver)
    return ArrayNode(
        meta=meta,
        nullable=nullable,
        min_items=s.get("minItems"),
        max_items=s.get("maxItems"),
        unique=bool(s.get("uniqueItems", False)),
        allow_duplicates=s.get("uniqueItems") is False,
        build_items=lambda: _part(items, resolver),
    )


def _values_by_key(
    patterns: Mapping[str, JsonSchema], additional: Any, resolver: Resolver[Any]
) -> Callable[[str], FormNode | None]:
    """The node for a free key: of the patterns it matches, else of ``additionalProperties``."""

    @cache
    def build(matching: tuple[str, ...]) -> FormNode | None:
        schemas = [patterns[pattern] for pattern in matching]
        if not schemas:
            schemas = [additional if isinstance(additional, Mapping | bool) else True]
        if any(schema is False for schema in schemas):
            return None
        return _part(schemas[0] if len(schemas) == 1 else {"allOf": schemas}, resolver)

    def value_node(key: str) -> FormNode | None:
        matches = {pattern: matches_pattern(pattern, key) for pattern in patterns}
        matching = tuple(pattern for pattern, match in matches.items() if match)
        # None: it can't be checked, so the key is given the benefit of the doubt
        unknown = [p for p, match in matches.items() if match is None and patterns[p] is not False]
        return build(matching or tuple(unknown[:1]))

    return value_node


def _object(s: dict[str, Any], meta: Meta, nullable: bool, resolver: Resolver[Any]) -> ObjectNode:
    properties: Mapping[str, JsonSchema] = s.get("properties", {})
    names = s.get("required", ())
    required = set() if isinstance(names, bool) else set(names)
    additional = s.get("additionalProperties", UNSET)
    patterns: Mapping[str, JsonSchema] = s.get("patternProperties", {})
    # what a free key can have, as long as it isn't known (false: it must not be there)
    every = ({} if value is True else value for value in (*patterns.values(), additional))
    kinds = list({repr(value): value for value in every if isinstance(value, Mapping)}.values())
    extra: JsonSchema | None
    if additional is True or (additional is UNSET and patterns):
        extra = True  # also for the keys that no pattern matches
    elif kinds:
        extra = cast("JsonSchema", kinds[0] if len(kinds) == 1 else {"anyOf": kinds})
    else:  # absent: free keys only when nothing else is declared
        extra = None if properties or additional is False else True

    def build_properties() -> tuple[Property, ...]:
        return tuple(
            Property(
                name=name,
                node=_part(prop, resolver),
                required=name in required,
                title=_text(prop.get("title")) if isinstance(prop, Mapping) else None,
            )
            for name, prop in properties.items()
            if prop is not False  # must not be there
        )

    return ObjectNode(
        meta=meta,
        nullable=nullable,
        build_properties=build_properties if properties else None,
        build_additional=(lambda: _part(extra, resolver)) if extra is not None else None,
        build_value=_values_by_key(patterns, additional, resolver) if patterns else None,
        key_patterns=(
            tuple(pattern for pattern, value in patterns.items() if value is not False)
            if additional is False
            else ()
        ),
        min_properties=s.get("minProperties"),
        max_properties=s.get("maxProperties"),
    )


# --- unions --------------------------------------------------------------------------


def _alternatives(
    s: dict[str, Any],
    keyword: str,
    alternatives: list[JsonSchema],
    meta: Meta,
    nullable: bool,
    resolver: Resolver[Any],
) -> FormNode:
    """``anyOf`` / ``oneOf``: a choice, an "or null", or a real union."""
    base = {key: value for key, value in s.items() if key not in {"oneOf", "anyOf"}}
    structural = {k: v for k, v in base.items() if k not in _ANNOTATIONS and k != "discriminator"}
    variants: list[tuple[dict[str, Any], Resolver[Any], JsonSchema]] = []
    for alternative in alternatives:
        schema, variant_resolver = normalize_schema(alternative, resolver)
        if structural:
            schema = merge_schemas(
                schema, {k: v for k, v in structural.items() if not k.startswith("x-")}
            )
        if is_null_schema(schema):
            nullable = True
            continue
        variants.append((schema, variant_resolver, alternative))

    if len(variants) == 1:  # "X or null": the variant itself, with the outer labels
        schema, variant_resolver, _ = variants[0]
        outer = {k: v for k, v in base.items() if k in _ANNOTATIONS or k.startswith("x-")}
        merged = {**schema, **outer}
        node = _node_from(merged, variant_resolver)
        return _with_nullable(node, nullable=True) if nullable else node

    consts = [const_value(schema) for schema, _, _ in variants]
    if variants and all(is_const for is_const, _ in consts):
        choices = tuple(
            Choice(value, _text(schema.get("title")) or _label(value), *_members(schema, 1))
            for (_, value), (schema, _, _) in zip(consts, variants, strict=True)
        )
        return ChoiceNode(meta=meta, nullable=nullable, choices=choices)

    discriminator = _discriminator(s, [schema for schema, _, _ in variants])
    mapping = _discriminator_mapping(s)

    def build_variants() -> tuple[Variant, ...]:
        return tuple(
            Variant(
                label=_variant_label(schema, raw, discriminator, mapping),
                node=_part(schema, variant_resolver, _node_from),
            )
            for schema, variant_resolver, raw in variants
        )

    return UnionNode(
        meta=meta, nullable=nullable, build_variants=build_variants, discriminator=discriminator
    )


def _type_union(
    s: dict[str, Any], types: list[str], meta: Meta, nullable: bool, resolver: Resolver[Any]
) -> UnionNode:
    """``type: [a, b]``: a union with one variant per type, sharing the other keywords."""
    rest = {k: v for k, v in s.items() if k not in _ANNOTATIONS and k != "type"}

    def build_variants() -> tuple[Variant, ...]:
        return tuple(
            Variant(label=kind, node=_typed(kind, rest, Meta(), False, resolver)) for kind in types
        )

    return UnionNode(meta=meta, nullable=nullable, build_variants=build_variants)


def _with_nullable(node: FormNode, *, nullable: bool) -> FormNode:
    if isinstance(node, NullNode):
        return node
    return replace(node, nullable=nullable)


def _discriminator(s: Mapping[str, Any], variants: list[dict[str, Any]]) -> str | None:
    """The property telling variants apart: declared, or one that's a const in every variant."""
    match s.get("discriminator"):
        case {"propertyName": str(name)}:
            return name
        case str(name):
            return name
    candidates: set[str] | None = None
    for variant in variants:
        props = variant.get("properties", {})
        names = {
            name
            for name, prop in props.items()
            if isinstance(prop, Mapping) and const_value(prop)[0]
        }
        candidates = names if candidates is None else candidates & names
    return min(candidates) if candidates else None


def _discriminator_mapping(s: Mapping[str, Any]) -> dict[str, str]:
    """``$ref`` -> tag, from an OpenAPI discriminator's ``mapping``."""
    match s.get("discriminator"):
        case {"mapping": Mapping() as mapping}:
            return {str(ref): str(tag) for tag, ref in mapping.items()}
    return {}


def _variant_label(  # noqa: PLR0911
    schema: Mapping[str, Any],
    raw: JsonSchema,
    discriminator: str | None,
    mapping: Mapping[str, str],
) -> str:
    if discriminator and isinstance(
        prop := schema.get("properties", {}).get(discriminator), Mapping
    ):
        is_const, value = const_value(prop)
        if is_const:
            return _label(value)
    ref = raw.get("$ref") if isinstance(raw, Mapping) else None
    if isinstance(ref, str) and ref in mapping:
        return mapping[ref]
    if title := schema.get("title"):
        return str(title)
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    if schema.get("x-decimal"):
        return "decimal"
    types, _ = schema_types(schema)
    if types == ["array"] and isinstance(items := schema.get("items"), Mapping):
        item_types, _ = schema_types(items)
        return f"list of {item_types[0]}" if item_types else "list"
    label = types[0] if types else (_infer_type(schema) or "value")
    return f"{label} ({schema['format']})" if schema.get("format") else label
