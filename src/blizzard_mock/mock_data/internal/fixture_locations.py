"""Locations of authored fixture fields, independent of model defaults."""

from dataclasses import dataclass
from typing import cast

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode


@dataclass(frozen=True)
class FixtureLocations:
    """Source locations indexed by YAML field names and sequence offsets."""

    source: str
    lines: dict[tuple[str | int, ...], int]

    def at(self, *path: str | int) -> str:
        """Find the nearest authored ancestor when a precise path is absent."""
        parts = path
        while parts not in self.lines and parts:
            parts = parts[:-1]
        return f"{self.source}:{self.lines.get(parts, 1)}"


def fixture_locations(text: str, source: str) -> FixtureLocations:
    """Index a valid YAML document without retaining its scalar values."""
    root = cast(Node | None, yaml.compose(text, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    lines: dict[tuple[str | int, ...], int] = {}

    def visit(node: Node, path: tuple[str | int, ...], ancestors: frozenset[int]) -> None:
        lines[path] = node.start_mark.line + 1
        if id(node) in ancestors:
            return
        ancestors = ancestors | {id(node)}
        if isinstance(node, MappingNode):
            for key, value in node.value:
                if isinstance(key, ScalarNode):
                    child = (*path, key.value)
                    visit(value, child, ancestors)
                    lines[child] = key.start_mark.line + 1
        elif isinstance(node, SequenceNode):
            for index, item in enumerate(node.value):
                visit(item, (*path, index), ancestors)

    if root is not None:
        visit(root, (), frozenset())
    return FixtureLocations(source, lines)
