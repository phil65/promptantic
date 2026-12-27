"""Validate the variants that were picked in unions, before the whole value is validated.

pydantic picks the member of a union by the value: miles become kilometers if both classes
have the same fields, and a date stays text in ``date | str``. If the user picked a variant,
its part of the value is validated with that member alone. The whole value then has an
instance there, which pydantic keeps. The members that the parts of a default or a starting
instance belong to count the same way: the form starts with them.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

from promptantic.form.nodes import (
    UNSET,
    ArrayNode,
    ObjectNode,
    TupleNode,
    UnionNode,
)
from promptantic.form.values import variant_index


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from promptantic.form.nodes import FormNode


type Path = tuple[str | int, ...]

type Picked = Mapping[Path, tuple[int, ...]]
"""The variants of unions: their indexes, by the path of the union in the value.

There's more than one for a path if a variant is a union itself. They are the ones the user
picked, or that a default or an instance has. The variant that other data only seems to
belong to isn't one of them: it's a guess, as long as the user leaves it as it is.
"""


class DefaultPicks(dict[Path, tuple[int, ...]]):
    """The variants in a node's default (``x-default-picks``).

    Not plain data: a JSON Schema from elsewhere can't have it.
    """


def default_picks(node: FormNode) -> Picked:
    """The variants that the parts of the node's default belong to, as far as it's known."""
    picks = node.meta.extensions.get("default-picks")
    return picks if isinstance(picks, DefaultPicks) else {}


def picks_inside(picked: Picked, path: Path) -> Picked:
    """The picks at ``path`` and below, by their paths from there."""
    count = len(path)
    if not count:
        return picked
    return {at[count:]: indexes for at, indexes in picked.items() if at[:count] == path}


def without_first(picked: Picked) -> Picked:
    """The picks inside a union's variant, for those from the union on."""
    inside = {path: indexes for path, indexes in picked.items() if path}
    if len(outer := picked.get((), ())) > 1:
        inside[()] = outer[1:]
    return inside


def is_inside(path: Path, others: Iterable[Path]) -> bool:
    """Whether ``path`` is one of ``others``, or below one."""
    return any(path[: len(other)] == other for other in others)


@dataclass(frozen=True)
class Replacement:
    """Puts instances into a value, for the variants that are picked."""

    picked: Picked
    instance: Callable[[FormNode, Any, tuple[Any, Any] | None, Path], Any]
    """The instance for a variant, by its part of the value: as entered, and with instances
    (``None``: nothing is picked inside)."""
    read: Callable[[FormNode, Any], Any]
    """What JSON is read as, if it matters that it's JSON (:data:`UNSET`: it doesn't)."""

    @cached_property
    def _above(self) -> frozenset[Path]:
        """The paths with a pick further inside."""
        return frozenset(path[:i] for path in self.picked for i in range(len(path)))

    def replaced(
        self, node: FormNode, value: Any, path: Path = (), level: int = 0
    ) -> tuple[Any, Any]:
        """``value`` with the instances, and with what the other parts are read as as well.

        From the inside to the outside: a picked variant can have more unions in it.

        Raises:
            ValueError: A union doesn't have the variant that's picked.
        """
        if level >= len(self.picked.get(path, ())) and path not in self._above:
            known = self.read(node, value)
            if known is not UNSET:
                return value, known
        parts: list[tuple[str | int, FormNode | None, Any]] = []
        match node, value:
            case ArrayNode(), list():
                parts = [(i, node.items, item) for i, item in enumerate(value)]
            case TupleNode(), list():
                nodes = [*node.positions, *[node.rest] * len(value)]
                parts = [(i, nodes[i], item) for i, item in enumerate(value)]
            case ObjectNode(), dict():
                declared = {prop.name: prop.node for prop in node.properties}
                parts = [
                    (key, declared.get(key) or node.value_node(key), item)
                    for key, item in value.items()
                ]
            case UnionNode(), _ if value is not None or not node.nullable:
                return self._union(node, value, path, level)
        if not parts:
            return value, value
        pairs = {
            key: (item, item) if part is None else self.replaced(part, item, (*path, key))
            for key, part, item in parts
        }
        some, every = ({key: pair[i] for key, pair in pairs.items()} for i in (0, 1))
        if isinstance(value, dict):
            return some, every
        return list(some.values()), list(every.values())

    def _union(self, node: UnionNode, value: Any, path: Path, level: int) -> tuple[Any, Any]:
        indexes = self.picked.get(path, ())
        if level >= len(indexes):
            index = variant_index(node, value)
            if index is None:
                return value, value
            return self.replaced(node.variants[index].node, value, path, level + 1)
        index = indexes[level]
        if type(index) is not int or not 0 <= index < len(node.variants):
            msg = f"There's no variant {index!r} of the {len(node.variants)} at {path}"
            raise ValueError(msg)
        variant = node.variants[index].node
        if len(indexes) > level + 1 and not isinstance(variant, UnionNode):
            raise ValueError(f"Variant {index} at {path} isn't a union with more variants")
        has_picks = path in self._above or len(indexes) > level + 1
        replaced = self.replaced(variant, value, path, level + 1) if has_picks else None
        instance = self.instance(variant, value, replaced, path)
        return instance, instance
