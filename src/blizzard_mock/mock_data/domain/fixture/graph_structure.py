"""The structure of an effective graph: what a chunk's visits and choices are checked against."""

from dataclasses import dataclass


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
    #: ``node`` or ``graph``: what ``to_node_name`` points at.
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
