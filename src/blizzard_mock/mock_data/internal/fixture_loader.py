"""Source-aware YAML adapter for fixture documents."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import yaml
from pydantic import TypeAdapter, ValidationError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ..domain.fixture.models import (
    ActivityFixture,
    AnyFixture,
    BacklogFixture,
    CodebaseFixture,
    GardeningFixture,
    GraphsFixture,
    RunnersFixture,
    ShellFixture,
)

_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MODELS = {
    "shell": ShellFixture,
    "codebase": CodebaseFixture,
    "backlog": BacklogFixture,
    "graphs": GraphsFixture,
    "gardening": GardeningFixture,
    "runners": RunnersFixture,
    "activity": ActivityFixture,
}
_ADAPTER: TypeAdapter[AnyFixture] = TypeAdapter(AnyFixture)


class FixtureRefusal(ValueError):
    """A fixture cannot be parsed or validated at the given source location."""


class _FixtureLoader(yaml.SafeLoader):
    def construct_object(self, node: Node, deep: bool = False) -> object:
        if isinstance(node, ScalarNode) and node.tag.startswith("tag:yaml.org,2002:"):
            tag = node.tag.removeprefix("tag:yaml.org,2002:")
            value = node.value.replace("_", "").lstrip("+-")
            invalid = (
                (tag in {"int", "float"} and not value)
                or (tag == "bool" and node.value.lower() not in self.bool_values)
                or (tag == "timestamp" and self.timestamp_regexp.match(node.value) is None)
            )
            if invalid:
                raise yaml.constructor.ConstructorError(None, None, f"invalid {tag} scalar", node.start_mark)
        try:
            # PyYAML's constructor method lacks complete type annotations.
            return cast(object, super().construct_object(node, deep=deep))  # pyright: ignore[reportUnknownMemberType]
        except (ValueError, OverflowError) as exc:
            if not isinstance(node, ScalarNode) or node.tag not in {
                "tag:yaml.org,2002:int",
                "tag:yaml.org,2002:float",
                "tag:yaml.org,2002:timestamp",
            }:
                raise
            raise yaml.constructor.ConstructorError(None, None, str(exc), node.start_mark) from exc


def parse_fixture(text: str, source: str, variables: Mapping[str, str]) -> AnyFixture:
    """Parse one fixture, substituting only variables supplied by the caller."""
    loader = _FixtureLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            raise FixtureRefusal(f"{source}:1: empty fixture")

        visited: set[int] = set()

        def substitute(current: Node) -> None:
            if id(current) in visited:
                return
            visited.add(id(current))
            if isinstance(current, ScalarNode) and current.tag == "tag:yaml.org,2002:str":

                def replace(match: re.Match[str]) -> str:
                    name = match.group(1)
                    if name not in variables:
                        line = current.start_mark.line + 1 + current.value[: match.start()].count("\n")
                        raise FixtureRefusal(f"{source}:{line}: unset variable {name}")
                    return variables[name]

                current.value = _VARIABLE.sub(replace, current.value)
            elif isinstance(current, MappingNode):
                for key, value in current.value:
                    substitute(key)
                    substitute(value)
            elif isinstance(current, SequenceNode):
                for value in current.value:
                    substitute(value)

        substitute(node)
        # PyYAML's loader constructor method lacks complete type annotations.
        data = cast(object, loader.construct_document(node))  # pyright: ignore[reportUnknownMemberType]
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else 1
        # YAML parser diagnostics include source excerpts, which can contain secret values.
        raise FixtureRefusal(f"{source}:{line}: invalid YAML") from None
    finally:
        # PyYAML's dispose method lacks a return annotation.
        loader.dispose()  # pyright: ignore[reportUnknownMemberType]

    def line_for(path: tuple[object, ...]) -> int:
        current = node
        for part in path:
            if isinstance(current, MappingNode):
                match = next(
                    ((key, value) for key, value in current.value if isinstance(key, ScalarNode) and key.value == part),
                    None,
                )
                if match is None:
                    continue  # Pydantic union branch labels are not YAML path components.
                key, current = match
                if part == path[-1]:
                    return key.start_mark.line + 1
            elif isinstance(current, SequenceNode) and isinstance(part, int) and 0 <= part < len(current.value):
                current = current.value[part]
        return current.start_mark.line + 1

    try:
        return _ADAPTER.validate_python(data)
    except ValidationError as exc:
        errors: list[str] = []
        kind = cast(dict[object, object], data).get("kind") if isinstance(data, dict) else None
        for error in exc.errors():
            path = error["loc"]
            if error["type"] == "union_tag_invalid":
                discriminator = error.get("ctx", {}).get("discriminator", "").strip("'")
                path = (*path, discriminator)
            suffix = ""
            if error["type"] == "extra_forbidden" and len(path) == 2 and isinstance(path[-1], str):
                owners = [name for name, model in _MODELS.items() if name != kind and path[-1] in model.model_fields]
                if owners:
                    suffix = f" (field belongs to kind {', '.join(owners)})"
            label = ".".join(str(part) for part in path)
            errors.append(f"{source}:{line_for(path)}: {label}: {error['msg']}{suffix}")
        raise FixtureRefusal("\n".join(errors)) from exc


def load_fixture(path: str | Path, variables: Mapping[str, str]) -> AnyFixture:
    """Read and parse a fixture file without consulting the environment."""
    file = Path(path)
    return parse_fixture(file.read_text(encoding="utf-8"), str(file), variables)
