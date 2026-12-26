"""Exceptions for promptantic."""

from schemez import jsonschema_utils


class PromptanticError(Exception):
    """Base exception for promptantic."""


class SchemaError(PromptanticError, jsonschema_utils.SchemaError):
    """A form can't be built from the JSON Schema (e.g. a ``$ref`` that leads nowhere)."""


class ValidationError(PromptanticError):
    """Raised when validation fails."""


class TypeHandlerError(PromptanticError):
    """Raised when a type handler fails."""


class NoHandlerError(TypeHandlerError):
    """Raised when no handler is found for a type."""
