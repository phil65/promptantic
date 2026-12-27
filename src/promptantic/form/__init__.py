"""The UI-independent core: JSON Schema -> form tree -> values -> validation.

Renderers (Textual, prompt-toolkit) build their widgets from the tree of
:func:`build_form`, check fields with :func:`field_errors` while the user types,
and hand the finished value to :meth:`FormTarget.validate`.
"""

from promptantic.form.build import SchemaError, build_form
from promptantic.form.nodes import (
    UNSET,
    AnyNode,
    ArrayNode,
    BooleanNode,
    Choice,
    ChoiceNode,
    FormNode,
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
from promptantic.form.target import (
    FormCancelledError,
    FormTarget,
    FormValidationError,
    Issue,
    starting_value,
    target_for,
)
from promptantic.form.values import (
    FieldError,
    allows_key,
    can_be_left_out,
    choice_index,
    empty_value,
    field_errors,
    format_text,
    initial_value,
    parse_text,
    plain_text,
    starts_as_empty_text,
    variant_index,
)


__all__ = [
    "UNSET",
    "AnyNode",
    "ArrayNode",
    "BooleanNode",
    "Choice",
    "ChoiceNode",
    "FieldError",
    "FormCancelledError",
    "FormNode",
    "FormTarget",
    "FormValidationError",
    "Issue",
    "Meta",
    "NullNode",
    "NumberNode",
    "ObjectNode",
    "Property",
    "SchemaError",
    "StringNode",
    "TupleNode",
    "UnionNode",
    "Variant",
    "allows_key",
    "build_form",
    "can_be_left_out",
    "choice_index",
    "empty_value",
    "field_errors",
    "format_text",
    "initial_value",
    "parse_text",
    "plain_text",
    "starting_value",
    "starts_as_empty_text",
    "target_for",
    "variant_index",
]
