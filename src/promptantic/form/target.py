"""What a form fills: a JSON Schema, or a Python type (pydantic model, dataclass, ...).

A target gives the schema the form is built from and validates the finished
value: JSON Schemas with :mod:`jsonschema` (Draft 2020-12, formats checked),
Python types with pydantic, which also turns the value into an instance.
"""

# jsonschema is only needed when a JSON Schema target is created: imported on first use
# on Python 3.15+ (PEP 810), a no-op before
__lazy_modules__ = frozenset({"jsonschema"})

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import dataclasses
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import cache, cached_property, partial
import json
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, cast, overload
import warnings

from jsonschema import Draft7Validator, Draft202012Validator, validators
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    PlainSerializer,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
    TypeAdapter,
    ValidationError,
    WrapSerializer,
)
from pydantic.errors import PydanticInvalidForJsonSchema
from pydantic.json_schema import GenerateJsonSchema
from pydantic_core import SchemaValidator, core_schema, to_jsonable_python

from promptantic.exceptions import SchemaError
from promptantic.form.build import build_form
from promptantic.form.nodes import (
    UNSET,
    ArrayNode,
    ChoiceNode,
    ObjectNode,
    StringNode,
    TupleNode,
    UnionNode,
)
from promptantic.form.picked import (
    DefaultPicks,
    Replacement,
    is_inside,
    picks_inside,
    without_first,
)
from promptantic.form.values import best_fit, choice_index, format_checker, variant_index


if TYPE_CHECKING:
    from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
    from jsonschema.protocols import Validator
    from pydantic.fields import FieldInfo
    from pydantic.json_schema import JsonSchemaValue

    from promptantic.form.nodes import FormNode, Unset
    from promptantic.form.picked import Path, Picked


@dataclass(frozen=True)
class Issue:
    """One problem with a finished value, at a path into it (``()``: the whole value)."""

    path: Path
    message: str


class FormCancelledError(Exception):
    """The user closed the form without submitting it."""


class FormValidationError(ValueError):
    """The finished value doesn't validate."""

    def __init__(self, issues: list[Issue]) -> None:
        self.issues = issues
        super().__init__(
            "; ".join(f"{'/'.join(map(str, i.path)) or '<root>'}: {i.message}" for i in issues)
        )


@dataclass(frozen=True)
class FormTarget[T]:
    """The schema a form is built from, and how its result is validated."""

    schema: Mapping[str, Any]
    validate_value: Callable[[Any], T]
    python_patterns: bool = False
    """Check patterns with look-around or backreferences while typing. Only :mod:`re` has
    them, which some patterns keep busy without end: not for schemas from elsewhere."""
    factories: Sequence[Callable[[FormNode], tuple[Any, Picked]]] = ()
    """Make the default of a node, by the numbers of ``x-default-factory`` in the schema.

    It comes with the variants of unions in it. They raise an error if the factory does, or
    if the form can't show the value.
    """
    defaults: Sequence[Callable[[FormNode, Any], Picked]] = ()
    """Find the variants in a node's default (given as data), by the numbers of
    ``x-default-object`` in the schema."""
    validate_picked: Callable[[Any, Picked], T] | None = None
    """Like ``validate_value``, for a value with variants that the user picked."""
    find_picks: Callable[[Any, Any], Picked] | None = None
    """The variants that the parts of an object belong to (given with its data)."""

    @property
    def title(self) -> str | None:
        return self.schema.get("title")

    def form_schema(self) -> Mapping[str, Any]:
        """The schema to build a form from, with what the default factories give now.

        Call it once per opened form. Only lists, maps and nullable fields get such a default:
        others that are empty are left out, and pydantic calls the factory. So is a field whose
        factory fails, or gives something that the form's value for it wouldn't become again:
        something without a JSON form, or that isn't valid.

        Defaults have the variants of unions in them, too (see
        :func:`~promptantic.form.picked.default_picks`).
        """
        if not self.factories and not self.defaults:
            return self.schema
        return _with_defaults(self.schema, self)

    def start(self, initial: Any) -> tuple[Any | Unset, Picked]:
        """``initial`` as the starting value of a form, and the variants of unions in it.

        They are known for the parts of instances, not for data that is JSON-like already.
        """
        value = starting_value(initial)
        if value is not UNSET and self.find_picks is not None:
            with contextlib.suppress(Exception):  # the user's code, e.g. of a class
                return value, self.find_picks(initial, value)
        return value, {}

    def validate(self, value: Any, picked: Picked | None = None) -> T:
        """The validated result (a model instance for Python types).

        Args:
            value: The value entered.
            picked: The variants that were picked in unions. For Python types, the result
                has these; without them, the ones that pydantic takes for the value. They
                are ignored at paths without a union, and for JSON Schemas.

        Raises:
            FormValidationError: With every issue found, not only the first.
            ValueError: A union doesn't have the variant with a picked index.
        """
        if picked and self.validate_picked is not None:
            return self.validate_picked(value, picked)
        return self.validate_value(value)


def _with_defaults(schema: Any, target: FormTarget[Any]) -> Any:
    if isinstance(schema, list):
        return [_with_defaults(part, target) for part in schema]
    if not isinstance(schema, dict):
        return schema
    result = {key: _with_defaults(part, target) for key, part in schema.items()}

    def node() -> FormNode:
        return build_form({**schema, "$defs": target.schema.get("$defs", {})})

    if "default" in schema:
        picks: Picked = {}
        if isinstance(number := schema.get("x-default-object"), int):
            with contextlib.suppress(Exception):  # the user's code, e.g. of a class
                picks = target.defaults[number](node(), schema["default"])
    elif isinstance(number := schema.get("x-default-factory"), int):
        if not _shows_factory_default(made_for := node()):
            return result
        try:
            result["default"], picks = target.factories[number](made_for)
        except Exception:  # noqa: BLE001  # the user's code, or not for a form
            return result
        # it's a value, also if it's empty: without it, the factory is called again
        result["x-filled-in"] = "factory"
    else:
        return result
    if picks:
        result["x-default-picks"] = DefaultPicks(picks)
    return result


def _shows_factory_default(node: FormNode) -> bool:
    is_collection = isinstance(node, ArrayNode) or (isinstance(node, ObjectNode) and node.is_map)
    return (is_collection or node.nullable) and not node.meta.read_only


@overload
def target_for[T](target: type[T]) -> FormTarget[T]: ...
@overload
def target_for(target: Mapping[str, Any]) -> FormTarget[dict[str, Any]]: ...
def target_for(target: type[Any] | Mapping[str, Any]) -> FormTarget[Any]:
    """The form target for a JSON Schema (as a mapping) or a Python type.

    A JSON Schema may come from somebody else: a ``$ref`` to something outside of it is
    never loaded, and a ``pattern`` that pydantic's regex engine can't compile
    (look-around, backreferences) isn't checked. Whoever receives the result has to
    validate it against such patterns.

    Raises:
        SchemaError: The JSON Schema isn't usable: a ``$ref`` leads nowhere (or outside), a
            keyword has a value of the wrong type, or a part refers only to itself.
    """
    if isinstance(target, Mapping):
        return _schema_target(target)
    return _type_target(target)


def _nullable(check: Any) -> Any:
    """Wrap a jsonschema validator keyword so OpenAPI ``nullable: true`` accepts ``None``."""

    def checked(validator: Any, value: Any, instance: Any, schema: Any) -> Any:
        if instance is not None or schema.get("nullable") is not True:
            yield from check(validator, value, instance, schema) or ()

    return checked


def _items(validator: Any, items: Any, instance: Any, schema: Any) -> Any:
    """``items``, also as the list of positions it was before 2020-12."""
    draft = Draft7Validator if isinstance(items, list) else Draft202012Validator
    return draft.VALIDATORS["items"](validator, items, instance, schema)


def _additional_items(validator: Any, items: Any, instance: Any, schema: Any) -> Any:
    """The items after those positions; without them the keyword means nothing."""
    if not isinstance(schema.get("items"), list):
        return None
    return Draft7Validator.VALIDATORS["additionalItems"](validator, items, instance, schema)


@cache
def _schema_validator() -> type[Validator]:
    """Draft 2020-12 validator that also understands OpenAPI's ``nullable: true``.

    And the tuples of older drafts: ``items`` as a list, with ``additionalItems``.
    """
    checks = {
        **Draft202012Validator.VALIDATORS,
        "items": _items,
        "additionalItems": _additional_items,
    }
    return validators.extend(
        Draft202012Validator, {name: _nullable(check) for name, check in checks.items()}
    )


def _schema_target(schema: Mapping[str, Any]) -> FormTarget[Any]:
    from promptantic.form.validator import find_errors, schema_validator

    checker = format_checker(lenient=False)
    validator = schema_validator(_schema_validator(), schema, checker)

    def validate(value: Any) -> Any:
        try:
            errors = sorted(
                find_errors(validator, value, checker), key=lambda e: list(e.absolute_path)
            )
        except SchemaError as exc:
            raise FormValidationError([Issue(path=(), message=str(exc))]) from exc
        except Exception as exc:  # e.g. nested too deeply, a number too large for a float
            msg = f"The value can't be checked ({type(exc).__name__})"
            raise FormValidationError([Issue(path=(), message=msg)]) from exc
        # one "required" error per missing property, each naming them all: keep each once
        issues = list(
            dict.fromkeys(issue for error in errors for issue in _issues_of(error, schema))
        )
        if issues:
            raise FormValidationError(issues)
        return value

    return FormTarget(schema=schema, validate_value=validate)


def _issues_of(error: JsonSchemaValidationError, schema: Mapping[str, Any]) -> list[Issue]:
    """Issues for a jsonschema error; a missing required property is placed at the property.

    jsonschema reports it at the object ("'name' is a required property"), so a form
    would show it away from the field.
    """
    path: Path = tuple(error.absolute_path)
    if error.validator == "required" and isinstance(error.instance, dict):
        missing = [name for name in error.validator_value if name not in error.instance]
        return [Issue(path=(*path, name), message="Field required") for name in missing]
    # jsonschema quotes the value: not a secret, nor an object or list that may contain one
    hidden = isinstance(error.instance, dict | list) or _is_secret(build_form(schema), path)
    return [Issue(path=path, message=_without_value(error) if hidden else error.message)]


def _is_secret(node: FormNode, path: Path) -> bool:
    """Whether the value at ``path`` belongs to a secret field."""
    if node.meta.write_only or (isinstance(node, StringNode) and node.secret):
        return True
    if isinstance(node, UnionNode):
        return any(_is_secret(variant.node, path) for variant in node.variants)
    if not path:
        return False
    parts: list[FormNode] = []
    match node, path[0]:
        case ArrayNode(), _:
            parts = [node.items]
        case TupleNode(), int(index):
            if index < len(node.positions):
                parts = [node.positions[index]]
            elif node.rest is not None:
                parts = [node.rest]
        case ObjectNode(), name:
            parts = [prop.node for prop in node.properties if prop.name == name]
            if not parts and (part := node.value_node(str(name))) is not None:
                parts = [part]
    return any(_is_secret(part, path[1:]) for part in parts)


def _without_value(error: JsonSchemaValidationError) -> str:
    value = repr(error.instance)
    if error.message.startswith(value):  # "'abc' is too short"
        return f"The value{error.message.removeprefix(value)}"
    if error.validator in ("items", "additionalItems", "unevaluatedItems"):  # quoted there
        return "Items that aren't allowed"
    # the others name keys or limits only, except for the schema ``false``
    return error.message if error.validator else "No value is allowed"


def unmask_secrets(value: Any) -> Any:
    """``value`` as form input, with ``SecretStr`` / ``SecretBytes`` as their real values.

    Everything is as pydantic dumps it, except for what is different in a form: secrets
    are not masked, and models and dataclasses have the properties of their JSON Schema
    (validation aliases, no computed fields, the fields excluded from output, too).
    """
    return _form_input(value, _dump(value), ())


_ANY: TypeAdapter[Any] = TypeAdapter(Any)


def _dump(value: Any) -> Any:
    try:
        return _ANY.dump_python(value, by_alias=True, warnings=False)
    except TypeError:  # a set of models: their dicts aren't hashable. The parts are dumped alone
        return value


def starting_value(initial: Any) -> Any | Unset:
    """``initial`` as it's given to a form (``None``: :data:`UNSET`, no starting value).

    Instances and other objects become the JSON-like value a form shows and edits.
    """
    if initial is None:
        return UNSET
    if isinstance(initial, Mapping):
        try:
            return jsonable(unmask_secrets(dict(initial)))
        except Exception:  # noqa: BLE001  # e.g. a serializer that fails
            return dict(initial)
    return jsonable(unmask_secrets(initial))


def jsonable(value: Any) -> Any:
    """``value`` as JSON-like data, with the parts as they are that have no such form.

    A field that isn't asked for keeps them (a callback, a client).
    """
    try:
        return to_jsonable_python(value)
    except ValueError, TypeError:
        match value:
            case dict():
                return {key: jsonable(part) for key, part in value.items()}
            case list() | tuple():
                return [jsonable(part) for part in value]
        return value


def _form_input(value: Any, dumped: Any, parents: tuple[Any, ...]) -> Any:  # noqa: PLR0911
    """What pydantic dumped for ``value``, with the parts replaced that a form needs otherwise."""
    if _is_one_of(value, parents):  # reached again through an excluded field
        return dumped
    match value, dumped:
        case ((SecretStr() | SecretBytes() | Secret()), _):
            raw = value.get_secret_value()
            return _form_input(raw, _dump(raw), (*parents, value))
        case RootModel(), _:
            return _form_input(getattr(value, "root", dumped), dumped, (*parents, value))
        case BaseModel(), _:
            by_name = _dumped_fields(type(value).model_fields, dumped)
            return _fields_input(value, _input_keys(value, dumped), by_name, parents)
        case _ if dataclasses.is_dataclass(value) and not isinstance(value, type):
            infos = getattr(value, "__pydantic_fields__", {})
            by_name = _dumped_fields(infos, dumped)
            names = [field.name for field in dataclasses.fields(value)]
            if not infos and isinstance(dumped, dict) and len(names) == len(dumped):
                by_name = dict(zip(names, dumped.values(), strict=True))
            return _fields_input(value, _input_keys(value, dumped), by_name, parents)
        case dict(), dict() if len(value) == len(dumped):
            items = zip(value.values(), dumped.items(), strict=True)
            return {key: _form_input(v, d, parents) for v, (key, d) in items}
        case [*_], [*_] if len(value) == len(dumped):
            return [_form_input(v, d, parents) for v, d in zip(value, dumped, strict=True)]
        case ((set() | frozenset()), _) if value is dumped:
            return [_form_input(v, v, parents) for v in value]
        case _:  # any other type, or one with an own serializer
            return dumped if dumped is value else _form_input(dumped, dumped, parents)


def _input_keys(value: Any, dumped: Any) -> dict[str, str]:
    """The properties of a model or dataclass in the JSON Schema, by the names of the fields."""
    if isinstance(value, BaseModel):
        infos = type(value).model_fields
        by_alias = value.model_config.get("validate_by_alias", True)
        keys = {name: _input_name(name, info) if by_alias else name for name, info in infos.items()}
        return keys | {name: name for name in value.model_extra or {}}
    infos = getattr(value, "__pydantic_fields__", {})
    names = [field.name for field in dataclasses.fields(value)]
    if not infos and isinstance(dumped, dict) and len(names) == len(dumped):
        keys = dict(zip(names, dumped, strict=True))  # aliases in Annotated[...]
    else:
        keys = {name: _input_name(name, infos.get(name)) for name in names}
    return {field.name: keys[field.name] for field in dataclasses.fields(value) if field.init}


def _is_one_of(value: Any, objects: tuple[Any, ...]) -> bool:
    return any(value is obj for obj in objects)


def _dumped_fields(infos: Mapping[str, FieldInfo], dumped: Any) -> dict[str, Any]:
    """The dumped values by field name (the extra ones, too)."""
    if not isinstance(dumped, dict):
        return {}
    names = {info.serialization_alias or name: name for name, info in infos.items()}
    return {names.get(key, key): value for key, value in dumped.items()}


def _fields_input(
    instance: Any, keys: dict[str, str], dumped: dict[str, Any], parents: tuple[Any, ...]
) -> dict[str, Any]:
    """The fields of a model or dataclass that are set (``model_construct()`` may skip some)."""
    parents = (*parents, instance)
    bytes_differ = _reads_own_bytes(instance)
    serialized = _own_serializers(instance)
    result: dict[str, Any] = {}
    for name, key in keys.items():
        try:
            value = getattr(instance, name)
        except AttributeError:
            continue
        if name in dumped:
            result[key] = _form_input(value, dumped[name], parents)
            if not _is_plain(result[key], bytes_differ=bytes_differ):
                text = _form_input(value, _json_field(instance, name, dumped[name]), parents)
                if "**********" not in str(text):  # a masked secret (in a set)
                    result[key] = text
            if name in serialized and not _is_one_of(value, parents):
                with contextlib.suppress(Exception):  # e.g. it can't be dumped otherwise
                    own = _form_input(value, _dump(value), parents)
                    if _is_plain(own, bytes_differ=bytes_differ):
                        candidates = [own, result[key], dumped[name]]
                        result[key] = _unserialized(instance, key, candidates)
        elif not _is_one_of(value, parents) and not isinstance(value, Iterator):
            # Excluded from output, often because it can't be dumped: a client, a callback, a
            # link to the parent, a stream that reading would use up. It is left out here, too
            with contextlib.suppress(Exception):
                result[key] = to_jsonable_python(_form_input(value, _dump(value), parents))
    return result


def _own_serializers(instance: Any) -> set[str]:
    """The fields whose output is made by the user's code (``field_serializer`` etc.)."""
    model = type(instance)
    infos = getattr(model, "__pydantic_fields__", {})
    names = {
        name
        for name, info in infos.items()
        if any(isinstance(item, PlainSerializer | WrapSerializer) for item in info.metadata)
    }
    if decorators := getattr(model, "__pydantic_decorators__", None):
        for serializer in decorators.field_serializers.values():
            names |= set(serializer.info.fields)
        if decorators.model_serializers:
            names.add("*")
    return set(infos) if "*" in names else names


def _unserialized(instance: Any, key: str, values: list[Any]) -> Any:
    """The field's value itself (the first), unless the output of its serializer fits better.

    A serializer's output isn't input in general: it may be rounded, or a list as one text.
    """
    values = [jsonable(value) for value in values]
    if all(value == values[0] for value in values):
        return values[0]
    with warnings.catch_warnings():  # about defaults: the form's own schema has them, too
        warnings.simplefilter("ignore")
        schema, _ = _form_schema(TypeAdapter(type(instance)))
    node = build_form(schema)
    fields = node.properties if isinstance(node, ObjectNode) else ()
    [field] = [prop.node for prop in fields if prop.name == key]
    return best_fit(field, values)


def _is_plain(value: Any, *, bytes_differ: bool) -> bool:
    """Whether ``value`` becomes the same JSON, no matter which field it's from."""
    match value:
        case bytes():  # the config of the model can say base64
            return not bytes_differ
        case dict():
            parts = [part for item in value.items() for part in item]
            return all(_is_plain(part, bytes_differ=bytes_differ) for part in parts)
        case list() | tuple() | set() | frozenset():
            return all(_is_plain(part, bytes_differ=bytes_differ) for part in value)
    try:
        to_jsonable_python(value)
    except ValueError, TypeError:  # e.g. a ZoneInfo, which its field turns into text
        return False
    return True


def _reads_own_bytes(instance: Any) -> bool:
    """Whether bytes are read from JSON as they are written (``ser_json_bytes`` can be alone)."""
    model = type(instance)
    config = getattr(model, "model_config", None) or getattr(model, "__pydantic_config__", {})
    return config.get("ser_json_bytes", "utf8") == config.get("val_json_bytes", "utf8")


def _json_field(instance: Any, name: str, dumped: Any) -> Any:
    """The field as it's dumped for JSON, ``dumped`` if it can't be.

    Not used for all fields: some values are meant for output only then (a ``timedelta`` with
    ``ser_json_timedelta="float"``, a serializer with ``when_used="json"``).
    """
    try:
        adapter = TypeAdapter(type(instance))
        fields = adapter.dump_python(instance, mode="json", include={name}, warnings=False)
        [value] = fields.values()
    except Exception:  # noqa: BLE001
        return dumped
    return value


def _input_name(name: str, info: FieldInfo | None) -> str:
    """The property of a field in the JSON Schema (validation aliases, as pydantic picks one)."""
    alias = None if info is None else info.validation_alias
    for choice in alias.choices if isinstance(alias, AliasChoices) else [alias]:
        match choice:
            case str():
                return choice
            case AliasPath(path=[str(key)]):
                return key
    return name


def _unless_skipped[T: Mapping[str, Any]](
    field: T, json_schema: Callable[[T], JsonSchemaValue]
) -> JsonSchemaValue:
    try:
        return json_schema(field)
    except PydanticInvalidForJsonSchema:
        extra = field.get("metadata", {}).get("pydantic_js_extra")
        if not isinstance(extra, dict) or not (extra.get("skip_prompt") or extra.get("readOnly")):
            raise
        return {}


@dataclass
class TypePart:
    """A part of a Python type, to validate a part of the value alone."""

    schema: core_schema.CoreSchema
    config: core_schema.CoreConfig | None
    """Of the class it belongs to (e.g. ``strict``)."""
    definitions: list[core_schema.CoreSchema] = field(default_factory=list)

    @cached_property
    def validator(self) -> SchemaValidator:
        schema = self.schema
        if self.definitions:
            schema = core_schema.definitions_schema(schema, self.definitions)
        return SchemaValidator(schema, self.config)


class _UnmaskedDefaults(GenerateJsonSchema):
    """JSON Schema tailored for interactive forms on Python types.

    * Unmasks ``SecretStr`` / ``SecretBytes`` defaults (the forms mask them in the UI).
    * Emits ``Decimal`` as a single pattern-validated string so input isn't rounded through float.
    * Marks fields with a default (or a factory) that pydantic fills in when they're left out
      (``x-filled-in``), so a form doesn't silently bring back a value the user removed.
    * Numbers the fields with a default factory (``x-default-factory``), collected in
      ``factories``.
    * Marks ordered sequences (``list[...]``, ``tuple[T, ...]``, ...) with ``uniqueItems: false``
      so lists of choices keep order and duplicates instead of becoming a multi-select set.
    * Numbers the values that pydantic doesn't read from JSON (``x-members``): enum members
      with a ``Decimal`` or a date, ``Literal[Kind.X]``. They are collected in ``members``.
    * Numbers the members of unions (``x-variant``), collected in ``variants``: which one
      the user picked decides about the result (:mod:`promptantic.form.picked`).
    * Numbers the objects of defaults (``x-default-object``), collected in ``defaults``: they
      say which members of unions the parts of the default are.
    * Numbers the types that are only read from JSON (``x-json-part``): Python code has to
      give an instance. They are collected in ``json_parts``.
    * Says that the keys of a ``dict`` have to match their pattern.
    * Accepts fields without a JSON Schema (a callback) if they aren't asked for.
    """

    members: ClassVar[list[Any]]  # one list per target: set by a subclass
    factories: ClassVar[list[TypePart]]
    variants: ClassVar[list[TypePart]]
    defaults: ClassVar[list[Any]]
    json_parts: ClassVar[list[TypePart]]
    _config_of_class: core_schema.CoreConfig | None = None

    def generate_inner(self, schema: Any) -> JsonSchemaValue:
        outer = self._config_of_class
        self._config_of_class = schema.get("config", outer)
        try:
            return super().generate_inner(schema)
        finally:
            self._config_of_class = outer

    def union_schema(self, schema: core_schema.UnionSchema) -> JsonSchemaValue:
        members: list[JsonSchemaValue] = []
        for choice in schema["choices"]:
            member = choice[0] if isinstance(choice, tuple) else choice
            # no members if it has no JSON Schema, which pydantic skips
            json_schema = super().union_schema({"type": "union", "choices": [member]})
            if json_schema.keys() == {"anyOf"}:  # a union in the union
                members += json_schema["anyOf"]
            else:
                members.append({**json_schema, "x-variant": self._part(member, self.variants)})
        # members that look the same in the form are one there
        unique = {repr({**member, "x-variant": None}): member for member in reversed(members)}
        return self.get_union_of_schemas(list(reversed(unique.values())))

    def _part(self, schema: core_schema.CoreSchema, parts: list[TypePart]) -> int:
        """The number of a part of the type in ``parts``, to which it's added if it's new."""
        for i, known in enumerate(parts):
            if known.schema is schema:
                return i
        parts.append(TypePart(schema, self._config_of_class))
        return len(parts) - 1

    def model_field_schema(self, schema: core_schema.ModelField) -> JsonSchemaValue:
        return _unless_skipped(schema, super().model_field_schema)

    def dataclass_field_schema(self, schema: core_schema.DataclassField) -> JsonSchemaValue:
        return _unless_skipped(schema, super().dataclass_field_schema)

    def enum_schema(self, schema: core_schema.EnumSchema) -> JsonSchemaValue:
        return self._with_members(super().enum_schema(schema), schema, schema["members"])

    def literal_schema(self, schema: core_schema.LiteralSchema) -> JsonSchemaValue:
        return self._with_members(super().literal_schema(schema), schema, schema["expected"])

    def _with_members(
        self, json_schema: JsonSchemaValue, schema: core_schema.CoreSchema, members: list[Any]
    ) -> JsonSchemaValue:
        raw = [member.value if isinstance(member, Enum) else member for member in members]
        accepts = SchemaValidator(schema).isinstance_python
        if all(accepts(to_jsonable_python(value)) for value in raw):
            return json_schema
        return {**json_schema, "x-members": [_number(member, self.members) for member in members]}

    def encode_default(self, dft: Any) -> Any:
        return super().encode_default(unmask_secrets(dft))

    def default_schema(self, schema: core_schema.WithDefaultSchema) -> JsonSchemaValue:
        json_schema = {**super().default_schema(schema), "x-filled-in": True}
        factory = schema.get("default_factory")
        if factory is not None and not schema.get("default_factory_takes_data"):
            json_schema["x-default-factory"] = self._part(schema, self.factories)
        default = schema.get("default")
        can_be_union = "anyOf" in json_schema or "$ref" in json_schema  # (it has a name)
        if "default" in json_schema and (can_be_union or not _is_scalar(default)):
            json_schema["x-default-object"] = _number(default, self.defaults)
        return json_schema

    def decimal_schema(self, schema: core_schema.DecimalSchema) -> JsonSchemaValue:
        json_schema: JsonSchemaValue = {
            "type": "string",
            "pattern": self.build_decimal_pattern(schema),
            "x-decimal": True,
        }
        limits = {key: schema.get(key) for key in ("ge", "gt", "le", "lt", "multiple_of")}
        if limits := {key: str(limit) for key, limit in limits.items() if limit is not None}:
            json_schema["x-decimal-limits"] = limits
        return json_schema

    def list_schema(self, schema: core_schema.ListSchema) -> JsonSchemaValue:
        json_schema = super().list_schema(schema)
        json_schema.setdefault("uniqueItems", False)
        return json_schema

    def deque_schema(self, schema: core_schema.DequeSchema) -> JsonSchemaValue:
        return {"uniqueItems": False, **super().deque_schema(schema)}

    def generator_schema(self, schema: core_schema.GeneratorSchema) -> JsonSchemaValue:
        return {"uniqueItems": False, **super().generator_schema(schema)}

    def dict_schema(self, schema: core_schema.DictSchema) -> JsonSchemaValue:
        json_schema = super().dict_schema(schema)
        if "patternProperties" in json_schema:  # pydantic refuses all other keys
            json_schema.setdefault("additionalProperties", False)
        return json_schema

    def tuple_schema(self, schema: core_schema.TupleSchema) -> JsonSchemaValue:
        json_schema = super().tuple_schema(schema)
        if "variadic_item_index" in schema and "prefixItems" not in json_schema:
            json_schema.setdefault("uniqueItems", False)
        return json_schema

    def json_or_python_schema(self, schema: core_schema.JsonOrPythonSchema) -> JsonSchemaValue:
        """``pydantic.Secret[...]`` as ``writeOnly``, which pydantic does for ``SecretStr`` only."""
        result = super().json_or_python_schema(schema)
        serializer = getattr(schema.get("serialization", {}).get("function"), "__name__", "")
        if serializer == "_serialize_secret":
            return {**result, "writeOnly": True}
        if schema["python_schema"]["type"] == "is-instance":
            return {**result, "x-json-part": self._part(schema, self.json_parts)}
        return result


def _is_scalar(value: Any) -> bool:
    return value is None or type(value) in (bool, int, float, str)


def _number(item: Any, items: list[Any]) -> int:
    """The index of ``item`` in ``items``, to which it's added if it isn't there."""
    for i, known in enumerate(items):
        if known is item:
            return i
    items.append(item)
    return len(items) - 1


def _form_schema(adapter: TypeAdapter[Any]) -> tuple[JsonSchemaValue, type[_UnmaskedDefaults]]:
    """The JSON Schema for a form, and what has the objects that the numbers in it stand for."""

    class Generator(_UnmaskedDefaults):
        members: ClassVar[list[Any]] = []
        factories: ClassVar[list[TypePart]] = []
        variants: ClassVar[list[TypePart]] = []
        defaults: ClassVar[list[Any]] = []
        json_parts: ClassVar[list[TypePart]] = []

    schema = adapter.json_schema(schema_generator=Generator)
    core = adapter.core_schema
    for part in (*Generator.factories, *Generator.variants, *Generator.json_parts):
        part.definitions = core["definitions"] if core["type"] == "definitions" else []
    return schema, Generator


def _with_members(node: FormNode, value: Any, members: list[Any]) -> Any:
    """``value`` with the Python objects (``members``) for the JSON values of choices."""
    match node, value:
        case ChoiceNode(), _:
            index = choice_index(node, value)
            if index is not None and (member := node.choices[index].member) is not None:
                return members[member]
        case ArrayNode(), list():
            return [_with_members(node.items, item, members) for item in value]
        case TupleNode(), list():
            rest = [] if node.rest is None else [node.rest] * len(value)
            parts = [*node.positions, *rest][: len(value)]
            items = [_with_members(p, v, members) for p, v in zip(parts, value, strict=False)]
            return items + value[len(items) :]
        case ObjectNode(), dict():
            declared = {prop.name: prop.node for prop in node.properties}
            return {
                key: item if part is None else _with_members(part, item, members)
                for key, item in value.items()
                for part in [declared.get(key) or node.value_node(key)]
            }
        case UnionNode(), _:
            index = variant_index(node, value)
            if index is not None:
                return _with_members(node.variants[index].node, value, members)
    return value


def _copied(value: Any) -> Any:
    """``value`` with new dicts and lists: validators may change the ones they get.

    A form that is asked again starts from what the user entered.
    """
    match value:
        case dict():
            return {key: _copied(part) for key, part in value.items()}
        case list():
            return [_copied(part) for part in value]
    return value


def _validated(
    validator: TypeAdapter[Any] | SchemaValidator,
    value: Any,
    members: list[Any],
    form: Callable[[], FormNode],
) -> Any:
    """The instance for a form's value (``members``: see :func:`_with_members`).

    Raises:
        ValidationError: The value isn't valid.
    """
    try:
        text = json.dumps(value)
    except TypeError, ValueError:  # it has other objects: starting values, picked variants
        text = None
    try:
        return validator.validate_python(_copied(value))
    except ValidationError as exc:
        problem = exc
    if text is not None:
        # The form's value is JSON-like: strict types take dates as text, tuples as
        # lists, ... from JSON only
        try:
            return validator.validate_json(text)
        except ValidationError as exc:
            problem = exc
    if members:
        try:
            return validator.validate_python(_with_members(form(), _copied(value), members))
        except ValidationError as exc:
            if exc.error_count() <= problem.error_count():  # without those about members
                problem = exc
    raise problem


class _Replaced(NamedTuple):
    """A value with instances for the variants that are picked."""

    both: tuple[Any, Any]
    """See :meth:`Replacement.replaced`."""
    problems: dict[Path, list[Issue]]
    """Where a part isn't valid for its variant."""
    failed: dict[Path, Exception]
    """Where the user's code couldn't validate a part alone."""
    used: set[Path]
    """Where there is a union with a pick."""


def _read(
    validator: TypeAdapter[Any] | SchemaValidator,
    node: FormNode,
    value: Any,
    replaced: tuple[Any, Any],
    members: list[Any],
    picked: Picked,
) -> Any:
    """Like :func:`_validated`, for a value with instances for the variants that are picked.

    The other parts are read as they are without them: as Python objects or, if that's an
    error, as JSON. JSON can't have the instances, so its texts are taken for strict types
    here, too, and the unions in it get what JSON is read as (the second of ``replaced``).

    Raises:
        ValidationError: The value isn't valid.
    """
    if not picked:
        return _validated(validator, value, members, lambda: node)
    read_as_json, json_problem = _is_read_as_json(validator, value)
    attempts = [lambda: _read_leniently(validator, node, replaced[1], members)]
    if not read_as_json:
        if members:
            with_members = partial(_with_members, node, _copied(replaced[0]), members)
            attempts.insert(0, lambda: validator.validate_python(with_members()))
        attempts.insert(0, lambda: validator.validate_python(_copied(replaced[0])))
    problems: list[ValidationError] = []
    for attempt in attempts:
        try:
            result = attempt()
            break
        except ValidationError as exc:
            problems.append(exc)
    else:
        raise min(problems, key=ValidationError.error_count)
    if json_problem is not None and len(problems) == len(attempts) - 1:
        for error in json_problem.errors():  # strict types refuse more than that
            at = error["loc"]
            is_picked = any(is_inside(at, [path]) or is_inside(path, [at]) for path in picked)
            if _is_strict(error["type"], members) and not is_picked:
                raise json_problem
    return result


def _is_strict(kind: str, members: list[Any]) -> bool:
    """Whether a value with this kind of error can be fine for types that aren't strict.

    JSON doesn't have the ``members`` of some enums: they have that error in any case.
    """
    return kind.endswith(("_type", "_parsing", "_inexact")) or (kind == "enum" and not members)


def _is_read_as_json(
    validator: TypeAdapter[Any] | SchemaValidator, value: Any
) -> tuple[bool, ValidationError | None]:
    """Whether a form's value is only valid as JSON; else the problem with that, if any."""
    try:
        validator.validate_python(_copied(value))
    except ValidationError:
        try:
            validator.validate_json(json.dumps(value))
        except ValidationError as exc:
            return False, exc
        except Exception:  # noqa: BLE001  # the starting values had other objects
            return False, None
        return True, None
    except Exception:  # noqa: BLE001  # the user's code: it can still be fine with instances
        return False, None
    return False, None


def _read_leniently(
    validator: TypeAdapter[Any] | SchemaValidator, node: FormNode, value: Any, members: list[Any]
) -> Any:
    """The instance for a value that has instances: strict types take texts from it.

    Raises:
        ValidationError: The value isn't valid.
    """
    try:
        return validator.validate_python(_copied(value), strict=False)
    except ValidationError:
        if not members:
            raise
        return validator.validate_python(_with_members(node, _copied(value), members), strict=False)


def _below(picked: Picked, path: Path) -> Picked:
    """The picks inside the variant at ``path``, by their paths in it."""
    return without_first(picks_inside(picked, path))


def _class_of(part: TypePart) -> Any:
    """The model or dataclass that a part of a type is."""
    schema: Any = part.schema
    refs = {definition.get("ref"): definition for definition in part.definitions}
    while schema is not None and "cls" not in schema:
        ref = schema.get("schema_ref")
        schema = schema.get("schema") if ref is None else refs.get(ref)
    return None if schema is None else schema["cls"]


def _same(a: Any, b: Any) -> bool:
    """Whether two objects are of the same types and equal, down to their parts."""
    if type(a) is not type(b):
        return False
    match a:
        case BaseModel():
            return _same(dict(a), dict(b))
        case dict():
            return a.keys() == b.keys() and all(_same(a[key], b[key]) for key in a)
        case [*_]:
            return len(a) == len(b) and all(map(_same, a, b, strict=True))
        case _ if dataclasses.is_dataclass(a):
            return _same(vars(a), vars(b)) if hasattr(a, "__dict__") else bool(a == b)
    return bool(a == b)


type _Picker = Callable[[UnionNode, Any], int | None]
"""The variant that an object belongs to (``None``: it isn't known)."""


def _find_picks(
    node: FormNode, value: Any, data: Any, pick: _Picker, *, typed: bool
) -> dict[Path, tuple[int, ...]]:
    """The variants of unions that the parts of ``value`` belong to.

    Args:
        node: The node of the value.
        value: The value, with instances.
        data: What the form shows for it.
        pick: Finds the variant for a part.
        typed: The value is part of an instance. Otherwise it can be data for a form, in which
            only the parts with other objects in them can tell.
    """
    if isinstance(value, Secret):
        value, typed = value.get_secret_value(), True
    parts: list[tuple[str | int, FormNode, Any, Any]] = []
    match node, data:
        case UnionNode(), _:
            if data is None and node.nullable:
                return {}
            found = pick(node, value) if typed or not _is_data(value) else None
            if found is None and isinstance(value, RootModel):  # of a union
                return _find_picks(node, value.root, data, pick, typed=True)
            index = variant_index(node, data) if found is None else found
            if index is None:
                return {}
            inside = _find_picks(node.variants[index].node, value, data, pick, typed=typed)
            deeper = inside.pop((), ())
            return inside if found is None else {(): (found, *deeper), **inside}
        case ArrayNode() | TupleNode(), [*_] if _is_sequence(value) and len(value) == len(data):
            nodes = (
                [node.items] * len(data)
                if isinstance(node, ArrayNode)
                else [*node.positions, *[node.rest] * len(data)]
            )
            parts = [
                (i, part, v, d)
                for i, (part, v, d) in enumerate(zip(nodes, value, data, strict=False))
                if part is not None
            ]
        case ObjectNode(), dict():
            typed = typed or not isinstance(value, Mapping)
            declared = {prop.name: prop.node for prop in node.properties}
            for key, item in _fields_of(value, data).items():
                if key in data and (part := declared.get(key) or node.value_node(key)):
                    parts.append((key, part, item, data[key]))
    if isinstance(value, RootModel):
        return _find_picks(node, value.root, data, pick, typed=True)
    return {
        (key, *path): indexes
        for key, part, item, shown in parts
        for path, indexes in _find_picks(part, item, shown, pick, typed=typed).items()
    }


def _fields_of(value: Any, data: dict[str, Any]) -> dict[str, Any]:
    """The parts of an object by the keys they have in its data."""
    if isinstance(value, BaseModel) or dataclasses.is_dataclass(value):
        has_infos = hasattr(value, "__pydantic_fields__")
        keys = _input_keys(value, None if has_infos else _dump(value))
        return {key: getattr(value, name) for name, key in keys.items() if hasattr(value, name)}
    if isinstance(value, Mapping) and len(value) == len(data):
        return dict(zip(data, value.values(), strict=True))
    return {}


def _is_sequence(value: Any) -> bool:
    """Whether the items are in the same order in the data (not for a set)."""
    return isinstance(value, Sequence) and not isinstance(value, str | bytes)


def _is_data(value: Any) -> bool:
    match value:
        case dict():
            return all(_is_data(part) for part in value.values())
        case list():
            return all(_is_data(part) for part in value)
    return _is_scalar(value)


def _type_target(target: type[Any]) -> FormTarget[Any]:
    adapter: TypeAdapter[Any] = TypeAdapter(target)

    def issues_of(problem: ValidationError, path: Path = ()) -> list[Issue]:
        # a union's variant is named by its tag: "card" in the form, not <Kind.CARD: 'card'>
        tags = {repr(m): to_jsonable_python(m.value) for m in members if isinstance(m, Enum)}
        return [
            Issue((*path, *(tags.get(part, part) for part in error["loc"])), error["msg"])
            for error in problem.errors()
        ]

    def validate(value: Any) -> Any:
        try:
            return _validated(adapter, value, members, lambda: build_form(schema))
        except ValidationError as exc:
            raise FormValidationError(issues_of(exc)) from exc

    @cache
    def union_of(numbers: tuple[int, ...]) -> SchemaValidator:
        """A union that gives the index of the member, too."""
        parts = [generator.variants[number] for number in numbers]

        def member(part: TypePart, index: int) -> core_schema.CoreSchema:
            def with_index(result: Any) -> tuple[int, Any]:
                return index, result

            return core_schema.no_info_after_validator_function(with_index, part.schema)

        union = core_schema.union_schema([member(part, i) for i, part in enumerate(parts)])
        return replace(parts[0], schema=union).validator

    def union_member(node: UnionNode, read: Callable[[SchemaValidator], Any]) -> Any:
        numbers = [variant.node.meta.extensions.get("variant") for variant in node.variants]
        if any(number is None for number in numbers):  # e.g. a discriminator decides
            return None
        try:
            return read(union_of(tuple(numbers)))
        except Exception:  # noqa: BLE001  # no member for it, or the user's code
            return None

    def read_json(node: FormNode, value: Any) -> Any:
        if (number := node.meta.extensions.get("json-part")) is not None:
            try:
                return generator.json_parts[number].validator.validate_json(json.dumps(value))
            except Exception:  # noqa: BLE001  # not valid, or the user's code
                return UNSET
        if not isinstance(node, UnionNode):
            return UNSET
        found = union_member(node, lambda union: union.validate_json(json.dumps(value)))
        return UNSET if found is None else found[1]

    def pick(node: UnionNode, value: Any) -> int | None:
        for i, variant in enumerate(node.variants):  # rather than a class it inherits from
            number = variant.node.meta.extensions.get("variant")
            if number is not None and _class_of(generator.variants[number]) is type(value):
                return i
        found = union_member(node, lambda union: union.validate_python(value))
        return None if found is None else found[0]

    def with_instances(node: FormNode, value: Any, picked: Picked) -> _Replaced:
        problems: dict[Path, list[Issue]] = {}
        failed: dict[Path, Exception] = {}
        used: set[Path] = set()

        def instance(
            variant: FormNode, part: Any, replaced: tuple[Any, Any] | None, path: Path
        ) -> Any:
            number = variant.meta.extensions.get("variant")
            if number is None:
                return replaced[0] if replaced else part
            validator = generator.variants[number].validator
            used.add(path)
            try:
                if replaced is None:
                    return _validated(validator, part, members, lambda: variant)
                return _read(validator, variant, part, replaced, members, _below(picked, path))
            except ValidationError as exc:
                found = issues_of(exc, path)
                # those of the variants inside are known: a union has one for every member
                problems[path] = problems.get(path, []) + [
                    issue for issue in found if not is_inside(issue.path, problems)
                ]
            except Exception as exc:  # noqa: BLE001  # the user's code, e.g. for the whole value
                failed[path] = exc
            return replaced[0] if replaced else part

        both = Replacement(picked, instance, read_json).replaced(node, value)
        return _Replaced(both, problems, failed, used)

    def validate_picked(value: Any, picked: Picked) -> Any:
        form = build_form(schema)
        both, problems, failed, used = with_instances(form, value, picked)
        issues = [issue for found in problems.values() for issue in found]
        try:
            result = _read(adapter, form, value, both, members, picked)
        except ValidationError as exc:  # those of the other fields, too
            others = [i for i in issues_of(exc) if not is_inside(i.path, problems)]
            raise FormValidationError(issues + others) from exc
        except Exception as exc:
            if issues:
                raise FormValidationError(issues) from exc
            # A validator can't handle an instance (e.g. it looks into a dict before): pydantic
            # has to pick the members. That's only fine if they are the same ones
            result = validate(value)
            failed = dict.fromkeys(used, exc)
        if issues:
            raise FormValidationError(issues)
        if failed:
            found = _find_picks(form, result, value, pick, typed=True)
            for path, exc in failed.items():
                if found.get(path) != picked[path]:
                    msg = f"A validator can't handle the picked kind ({type(exc).__name__}: {exc})"
                    issues.append(Issue(path, msg))
            if issues:
                raise FormValidationError(issues)
        return result

    def picks_of(node: FormNode, value: Any, data: Any, *, typed: bool) -> tuple[Picked, _Replaced]:
        """The variants in an object, as far as they can be made from its data again."""
        picked: Picked = _find_picks(node, value, data, pick, typed=typed)
        replaced = with_instances(node, data, picked)
        if replaced.problems or replaced.failed:
            wrong = [*replaced.problems, *replaced.failed]
            picked = {path: found for path, found in picked.items() if not is_inside(path, wrong)}
            replaced = with_instances(node, data, picked)
        return picked, replaced

    def default(part: TypePart, node: FormNode) -> tuple[Any, Picked]:
        value = cast("Any", part.schema)["default_factory"]()
        shown = jsonable(unmask_secrets(value))
        json.dumps(shown)
        picked, replaced = picks_of(node, value, shown, typed=True)
        results = [_read(part.validator, node, shown, replaced.both, members, picked)]
        with contextlib.suppress(ValidationError):  # another field can make it be read as JSON
            results.append(_read_leniently(part.validator, node, replaced.both[1], members))
        if not all(_same(result, value) for result in results):
            raise ValueError("The form can't tell what it is")
        return shown, picked

    schema, generator = _form_schema(adapter)
    members = generator.members
    has_unions = bool(generator.variants)
    return FormTarget(
        schema=schema,
        validate_value=validate,
        python_patterns=True,
        factories=[partial(default, part) for part in generator.factories],
        defaults=[
            lambda node, data, value=value: picks_of(node, value, data, typed=True)[0]
            for value in (generator.defaults if has_unions else ())
        ],
        validate_picked=validate_picked if has_unions else None,
        find_picks=(
            (lambda value, data: picks_of(build_form(schema), value, data, typed=False)[0])
            if has_unions
            else None
        ),
    )
