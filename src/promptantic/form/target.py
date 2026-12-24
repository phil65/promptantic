"""What a form fills: a JSON Schema, or a Python type (pydantic model, dataclass, ...).

A target gives the schema the form is built from and validates the finished
value: JSON Schemas with :mod:`jsonschema` (Draft 2020-12, formats checked),
Python types with pydantic, which also turns the value into an instance.
"""

# jsonschema is only needed when a JSON Schema target is created: imported on first use
# on Python 3.15+ (PEP 810), a no-op before
__lazy_modules__ = frozenset({"jsonschema"})

from collections.abc import Mapping
import dataclasses
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, overload

from jsonschema import Draft202012Validator
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    RootModel,
    SecretBytes,
    SecretStr,
    TypeAdapter,
    ValidationError,
)
from pydantic.json_schema import GenerateJsonSchema

from promptantic.form.values import format_checker


if TYPE_CHECKING:
    from collections.abc import Callable

    from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
    from pydantic.fields import FieldInfo


type Path = tuple[str | int, ...]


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

    @property
    def title(self) -> str | None:
        return self.schema.get("title")

    def validate(self, value: Any) -> T:
        """The validated result (a model instance for Python types).

        Raises:
            FormValidationError: With every issue found, not only the first.
        """
        return self.validate_value(value)


@overload
def target_for[T](target: type[T]) -> FormTarget[T]: ...
@overload
def target_for(target: Mapping[str, Any]) -> FormTarget[dict[str, Any]]: ...
def target_for(target: type[Any] | Mapping[str, Any]) -> FormTarget[Any]:
    """The form target for a JSON Schema (as a mapping) or a Python type."""
    if isinstance(target, Mapping):
        return _schema_target(target)
    return _type_target(target)


def _schema_target(schema: Mapping[str, Any]) -> FormTarget[Any]:
    validator = Draft202012Validator(schema, format_checker=format_checker(lenient=False))

    def validate(value: Any) -> Any:
        errors = sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
        # one "required" error per missing property, each naming them all: keep each once
        issues = list(dict.fromkeys(issue for error in errors for issue in _issues_of(error)))
        if issues:
            raise FormValidationError(issues)
        return value

    return FormTarget(schema=schema, validate_value=validate)


def _issues_of(error: JsonSchemaValidationError) -> list[Issue]:
    """Issues for a jsonschema error; a missing required property is placed at the property.

    jsonschema reports it at the object ("'name' is a required property"), so a form
    would show it away from the field.
    """
    path: Path = tuple(error.absolute_path)
    if error.validator == "required" and isinstance(error.instance, dict):
        missing = [name for name in error.validator_value if name not in error.instance]
        return [Issue(path=(*path, name), message="Field required") for name in missing]
    return [Issue(path=path, message=error.message)]


def unmask_secrets(value: Any) -> Any:  # noqa: PLR0911
    """``value`` as form input, with ``SecretStr`` / ``SecretBytes`` as their real values.

    Models and dataclasses become dicts, keyed like the properties of their JSON Schema.
    What has neither inside is returned unchanged.
    """
    match value:
        case SecretStr() | SecretBytes():
            return value.get_secret_value()
        case RootModel():
            return unmask_secrets(value.root)
        case BaseModel():
            return _model_input(value)
        case dict():
            entries = {k: unmask_secrets(v) for k, v in value.items()}
            return value if all(entries[k] is v for k, v in value.items()) else entries
        case list() | tuple() | set() | frozenset():
            items = [unmask_secrets(v) for v in value]
            return value if all(a is b for a, b in zip(items, value, strict=True)) else items
        case _ if dataclasses.is_dataclass(value) and not isinstance(value, type):
            infos: Mapping[str, FieldInfo] = getattr(value, "__pydantic_fields__", {})
            return {
                _input_name(field.name, infos.get(field.name)): unmask_secrets(
                    getattr(value, field.name)
                )
                for field in dataclasses.fields(value)
                if field.init
            }
        case _:
            return value


def _model_input(model: BaseModel) -> dict[str, Any]:
    """The model's values as its validation takes them (``model_dump()`` is for output).

    Also has the fields excluded from output, and the extra ones.
    """
    dumped = model.model_dump(warnings=False)
    by_alias = model.model_config.get("validate_by_alias", True)
    result: dict[str, Any] = {}
    for name, info in type(model).model_fields.items():
        value = getattr(model, name)
        converted = unmask_secrets(value)
        if converted is value and isinstance(dumped, dict):
            converted = dumped.get(name, value)  # a type may need the field's own serializer
        result[_input_name(name, info) if by_alias else name] = converted
    return result | unmask_secrets(model.model_extra or {})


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


class _UnmaskedDefaults(GenerateJsonSchema):
    """JSON Schema with the real defaults of secret fields.

    pydantic writes a ``SecretStr`` default as ``"**********"``; a form taking that as
    the starting value would replace the declared default with the mask. The forms show
    secret fields masked.
    """

    def encode_default(self, dft: Any) -> Any:
        return super().encode_default(unmask_secrets(dft))


def _type_target(target: type[Any]) -> FormTarget[Any]:
    adapter: TypeAdapter[Any] = TypeAdapter(target)

    def validate(value: Any) -> Any:
        try:
            return adapter.validate_python(value)
        except ValidationError as exc:
            issues = [
                Issue(path=tuple(error["loc"]), message=error["msg"]) for error in exc.errors()
            ]
            raise FormValidationError(issues) from exc

    schema = adapter.json_schema(schema_generator=_UnmaskedDefaults)
    return FormTarget(schema=schema, validate_value=validate)
