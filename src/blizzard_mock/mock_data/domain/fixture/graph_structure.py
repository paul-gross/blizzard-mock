"""The structure of an effective graph: what a chunk's visits and choices are checked against."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast


@dataclass(frozen=True)
class GraphNode:
    node_id: str
    name: str
    executor: str
    judged_by: str
    #: The node's choices by name, each with its choice id.
    choices: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class GraphEdge:
    from_node_id: str
    choice_id: str
    to_node_name: str
    #: ``node``, ``done``, ``escalate``, or ``graph``: what ``to_node_name`` points at.
    target_kind: str = "node"


@dataclass(frozen=True)
class GraphStructure:
    graph_id: str
    name: str
    entry_node_id: str
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]

    def node(self, name: str) -> GraphNode | None:
        return next((node for node in self.nodes if node.name == name), None)

    def node_by_id(self, node_id: str) -> GraphNode | None:
        return next((node for node in self.nodes if node.node_id == node_id), None)

    def edges_from(self, node_id: str) -> tuple[GraphEdge, ...]:
        return tuple(edge for edge in self.edges if edge.from_node_id == node_id)


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def structure_of_definition(definition: Mapping[str, object]) -> GraphStructure | None:
    """The structure a graph definition declares, for a graph this apply posts and the hub does not hold yet.

    Node and choice ids are the names they are read by, since the hub mints the real ones when it stores the graph."""
    entry = definition.get("entry")
    raw_nodes = _mapping(definition.get("nodes"))
    if not isinstance(entry, str) or not raw_nodes:
        return None
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    for name, body in raw_nodes.items():
        spec = _mapping(body)
        judgement = _mapping(spec.get("judgement"))
        listed: list[tuple[str, str]] = []
        for choice, target in _mapping(judgement.get("choices")).items():
            choice_id = f"{name}/{choice}"
            listed.append((choice, choice_id))
            destination = _mapping(target).get("to")
            if isinstance(destination, str):
                edges.append(GraphEdge(name, choice_id, destination))
            elif destination is not None:
                edges.append(GraphEdge(name, choice_id, str(destination), "graph"))
        nodes.append(
            GraphNode(
                name,
                name,
                str(spec.get("executor", "runner")),
                str(judgement.get("by", "worker")),
                tuple(listed),
            )
        )
    return GraphStructure("", str(definition.get("name", "")), entry, tuple(nodes), tuple(edges))
