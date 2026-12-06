"""Graph fixture reconciliation against the effective public graph inventory."""

from collections.abc import Mapping, Sequence
from typing import Protocol, cast

import yaml

from .application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from .models import GraphsFixture


class GraphReader(Protocol):
    def graphs(self, names: frozenset[str]) -> Mapping[str, str]: ...


class GraphHandler:
    def __init__(self, reader: GraphReader, *, inventory_unknown: bool = False) -> None:
        self._reader = reader
        self._inventory_unknown = inventory_unknown

    def validate(self, documents: Sequence[Document]) -> None:
        seen: set[str] = set()
        for document in documents:
            fixture = cast(GraphsFixture, document.fixture)
            for index, graph in enumerate(fixture.graphs):
                name = str(graph.definition["name"])
                if name in seen:
                    raise ApplicationRefusal(f"{document.location(('graphs', index))}: duplicate graph name {name}")
                seen.add(name)

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        names = frozenset(
            str(graph.definition["name"])
            for document in documents
            for graph in cast(GraphsFixture, document.fixture).graphs
        )
        held = self._reader.graphs(names)
        intentions: list[Intention] = []
        differences: list[Difference] = []
        for document in documents:
            fixture = cast(GraphsFixture, document.fixture)
            for index, name in enumerate(fixture.packaged):
                if name not in held and not self._inventory_unknown:
                    raise ApplicationRefusal(
                        f"{document.location(('packaged', index))}: unresolved graph reference {name}"
                    )
            for graph in fixture.graphs:
                definition = graph.definition
                name = str(definition["name"])
                serialized = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
                if name not in held:
                    intentions.append(Intention("graph", name, "create", {"definition_yaml": serialized}))
                    continue
                current = held[name]
                if yaml.safe_load(current) != definition:
                    differences.append(Difference("graph", name, "definition_yaml", current, serialized))
                    intentions.append(Intention("graph", name, "unreconciled"))
                else:
                    intentions.append(Intention("graph", name, "unchanged"))
        return ApplicationPlan(tuple(intentions), tuple(differences))
