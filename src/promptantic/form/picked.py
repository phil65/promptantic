"""Validate the variants that were picked in unions, before the whole value is validated.

pydantic picks the member of a union by the value: miles become kilometers if both classes
have the same fields, and a date stays text in ``date | str``. If the user picked a variant,
its part of the value is validated with that member alone. The whole value then has an
instance there, which pydantic keeps.
"""

from functools import cached_property
from typing import TYPE_CHECKING, Any

from pydantic_core import SchemaValidator, core_schema

from promptantic.form.nodes import ArrayNode, ObjectNode, TupleNode, UnionNode
from promptantic.form.values import variant_index


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from promptantic.form.nodes import FormNode


type Path = tuple[str | int, ...]

type Picked = Mapping[Path, tuple[int, ...]]
"""The variants the user picked: their indexes, by the path of the union in the value.

There's more than one for a path if a variant is a union itself. The variant that a starting
value seems to belong to isn't picked: it's a guess, as long as the user leaves it as it is.
"""


class UnionMember:
    """A member of a union in a Python type; ``x-variant`` in the schema is its number."""

    def __init__(
        self, schema: core_schema.CoreSchema, config: core_schema.CoreConfig | None
    ) -> None:
        self.schema = schema
        self.config = config
        """Of the class that the union is a field of (e.g. ``strict``)."""
        self.definitions: list[core_schema.CoreSchema] = []

    @cached_property
    def validator(self) -> SchemaValidator:
        schema = self.schema
        if self.definitions:
            schema = core_schema.definitions_schema(schema, self.definitions)
        return SchemaValidator(schema, self.config)


def replace_picked(
    node: FormNode,
    value: Any,
    picked: Picked,
    replace: Callable[[FormNode, Any, Path], Any],
    *,
    path: Path = (),
    level: int = 0,
) -> Any:
    """``value`` with what ``replace(variant, part, path)`` gives for each picked variant.

    From the inside to the outside: a picked variant can have more unions in it.
    """

    def part(inner: FormNode | None, item: Any, key: str | int) -> Any:
        if inner is None:
            return item
        return replace_picked(inner, item, picked, replace, path=(*path, key))

    match node, value:
        case ArrayNode(), list():
            return [part(node.items, item, i) for i, item in enumerate(value)]
        case TupleNode(), list():
            nodes = [*node.positions, *[node.rest] * len(value)]
            return [part(nodes[i], item, i) for i, item in enumerate(value)]
        case ObjectNode(), dict():
            declared = {prop.name: prop.node for prop in node.properties}
            return {
                key: part(declared.get(key) or node.value_node(key), item, key)
                for key, item in value.items()
            }
        case UnionNode(), _ if value is not None or not node.nullable:
            indexes = picked.get(path, ())
            is_picked = level < len(indexes)
            index = indexes[level] if is_picked else variant_index(node, value)
            if index is not None:
                variant = node.variants[index].node
                value = replace_picked(variant, value, picked, replace, path=path, level=level + 1)
                return replace(variant, value, path) if is_picked else value
    return value
