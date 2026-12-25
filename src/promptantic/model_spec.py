"""Describe a model as data, fill that description with a form, get a pydantic class.

:class:`ModelSpec` is an ordinary pydantic model, so :func:`promptantic.fill` asks for
it like for any other: field by field, nested objects recursively. The filled spec
becomes a JSON Schema (:meth:`ModelSpec.json_schema`) or a pydantic class
(:meth:`ModelSpec.model_class`, built with :func:`pydantic.create_model`).
"""

import datetime as dt
import json
from types import GenericAlias
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    create_model,
    field_validator,
    model_validator,
)


type FieldType = Literal[
    "string", "integer", "number", "boolean", "date", "datetime", "email", "uri", "list", "object"
]
type ItemType = Literal["string", "integer", "number", "boolean"]

_SCHEMAS: dict[str, dict[str, Any]] = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "format": "date"},
    "datetime": {"type": "string", "format": "date-time"},
    "email": {"type": "string", "format": "email"},
    "uri": {"type": "string", "format": "uri"},
}


class FieldSpec(BaseModel):
    """One field of a model being designed."""

    # pydantic doesn't allow field names with a leading underscore
    name: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    type: FieldType = "string"
    required: bool = True
    default: str | None = Field(
        default=None, description="As you'd type it: 42, true, a text, or JSON for lists"
    )
    description: str | None = None
    items: ItemType = Field(default="string", description="Item type (for lists)")
    fields: list[FieldSpec] = Field(default=[], description="Its fields (for objects)")

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        """Reject names pydantic doesn't allow (its other methods can be field names)."""
        protected = value.startswith(("model_dump", "model_validate")) and hasattr(BaseModel, value)
        if protected or value == "model_config":
            msg = f"{value!r} is reserved by pydantic"
            raise ValueError(msg)
        return value

    @field_validator("default")
    @classmethod
    def _check_default(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject a default that isn't a value of the field's type (here, in the form)."""
        if value is not None and (kind := info.data.get("type")) is not None:
            _parse_default(kind, value)  # raises ValueError, shown at the field
        return value

    @field_validator("fields")
    @classmethod
    def _check_fields(cls, value: list[FieldSpec]) -> list[FieldSpec]:
        return _unique_names(value)

    @model_validator(mode="after")
    def _check_default_fits(self) -> Self:
        """Reject a default the field's type doesn't accept (list items, object fields).

        Runs after ``items`` and ``fields`` are known; a default that only parses
        (a JSON list of the wrong items) would otherwise make ``model_class()`` build
        a model with an invalid default.
        """
        if self.default is not None:
            value = _parse_default(self.type, self.default)
            try:
                TypeAdapter(_annotation("Default", self)).validate_python(value)
            except ValidationError as exc:
                problems = "; ".join(
                    f"{'.'.join(map(str, e['loc'])) or 'value'}: {e['msg']}" for e in exc.errors()
                )
                msg = f"Default doesn't fit the field's type ({problems})"
                raise ValueError(msg) from None
        return self

    def json_schema(self) -> dict[str, Any]:
        """The field as a JSON Schema property."""
        match self.type:
            case "list":
                schema: dict[str, Any] = {"type": "array", "items": dict(_SCHEMAS[self.items])}
            case "object":
                schema = _object_schema(self.fields)
            case kind:
                schema = dict(_SCHEMAS[kind])
        if self.description:
            schema["description"] = self.description
        if self.default is not None:
            schema["default"] = _parse_default(self.type, self.default)
        return schema


class ModelSpec(BaseModel):
    """A model being designed: its name, description and fields."""

    name: str = Field(min_length=1, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    description: str | None = None
    fields: list[FieldSpec] = Field(min_length=1)

    @field_validator("fields")
    @classmethod
    def _check_fields(cls, value: list[FieldSpec]) -> list[FieldSpec]:
        return _unique_names(value)

    def json_schema(self) -> dict[str, Any]:
        """The model as a JSON Schema object."""
        schema = {"title": self.name, **_object_schema(self.fields)}
        if self.description:
            schema["description"] = self.description
        return schema

    def model_class(
        self, *, base: type[BaseModel] | tuple[type[Any], ...] = BaseModel
    ) -> type[BaseModel]:
        """A pydantic class for the spec (nested objects become nested classes).

        Args:
            base: The base class, or several (a tuple, as for ``create_model``).
        """
        return _model_class(self.name, self.fields, base=base, doc=self.description)


_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "date": dt.date,
    "datetime": dt.datetime,
    "email": Annotated[str, Field(json_schema_extra={"format": "email"})],
    "uri": Annotated[str, Field(json_schema_extra={"format": "uri"})],
}


def _model_class(
    name: str,
    fields: list[FieldSpec],
    *,
    base: type[BaseModel] | tuple[type[Any], ...],
    doc: str | None,
) -> type[BaseModel]:
    definitions: dict[str, Any] = {}
    for spec in fields:
        annotation = _annotation(name, spec)
        if spec.default is not None:
            default: Any = _parse_default(spec.type, spec.default)
        elif spec.required:
            default = ...
        else:
            annotation, default = annotation | None, None
        # validate_default: the default is the parsed text (an ISO date string, a dict for
        # a nested model); validated, instances get a date / a nested model instance
        field = Field(default, description=spec.description, validate_default=True)
        definitions[spec.name] = (annotation, field)
    return create_model(name, __base__=base, __doc__=doc, **definitions)


def _annotation(model_name: str, spec: FieldSpec) -> Any:
    """The type of the field ``spec`` (nested objects become classes named after both)."""
    match spec.type:
        case "list":
            return GenericAlias(list, (_TYPES[spec.items],))
        case "object":
            return _model_class(
                f"{model_name}{spec.name.title().replace('_', '')}",
                spec.fields,
                base=BaseModel,
                doc=None,
            )
        case kind:
            return _TYPES[kind]


def _object_schema(fields: list[FieldSpec]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {field.name: field.json_schema() for field in fields},
        "required": [field.name for field in fields if field.required and field.default is None],
    }


def _unique_names(fields: list[FieldSpec]) -> list[FieldSpec]:
    seen: set[str] = set()
    for spec in fields:
        if spec.name in seen:
            msg = f"Duplicate field name: {spec.name}"
            raise ValueError(msg)
        seen.add(spec.name)
    return fields


_TRUE = frozenset({"true", "yes", "y", "on", "1"})
_FALSE = frozenset({"false", "no", "n", "off", "0"})


def _parse_default(kind: str, text: str) -> Any:
    """A default typed as text, as a value of the field's type.

    Raises:
        ValueError: The text isn't a value of that type.
    """
    match kind:
        case "integer":
            try:
                return int(text)
            except ValueError:
                msg = f"Not an integer: {text!r}"
                raise ValueError(msg) from None
        case "number":
            try:
                return float(text)
            except ValueError:
                msg = f"Not a number: {text!r}"
                raise ValueError(msg) from None
        case "boolean":
            answer = text.strip().lower()
            if answer not in _TRUE | _FALSE:
                msg = f"Not a boolean (true / false, yes / no): {text!r}"
                raise ValueError(msg)
            return answer in _TRUE
        case "list" | "object":
            try:
                value = json.loads(text)
            except ValueError:
                msg = f"Not valid JSON: {text!r}"
                raise ValueError(msg) from None
            expected = list if kind == "list" else dict
            if not isinstance(value, expected):
                msg = f"Expected a JSON {'list' if kind == 'list' else 'object'}: {text!r}"
                raise ValueError(msg)  # noqa: TRY004 (pydantic reports ValueError only)
            return value
        case "date" | "datetime":
            try:
                value = (dt.date if kind == "date" else dt.datetime).fromisoformat(text)
            except ValueError:
                msg = f"Not an ISO {kind} (e.g. 2026-11-26): {text!r}"
                raise ValueError(msg) from None
            # normalized: pydantic would read a compact "20261126" as a Unix timestamp
            return value.isoformat()
        case _:
            return text
