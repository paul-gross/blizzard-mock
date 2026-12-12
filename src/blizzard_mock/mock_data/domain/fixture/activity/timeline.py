"""A chunk's visits: the nodes it stood at, each with its lease epoch, owner, and the transition out of it.

The timeline is derived from the declaration and the chunk's graph alone, so the plan can refuse a node, a choice,
or a date the hub would not hold, and the store contribution can write the same visits as rows.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..graph_structure import GraphNode, GraphStructure
from ..models import Chunk, Done, NeedsHuman, Paused, Question, Running, Stopped, WaitingOnHuman
from ..time import resolve_fixture_instant

#: The owner of a visit at a node the hub executes itself.
HUB = "hub"
#: The terminal every ``done`` chunk ends at, as the hub records it.
TERMINAL = "done"
#: How long a visit lasts when nothing dated follows it.
STEP = timedelta(seconds=1)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class TimelineRefusal(ValueError):
    """A declaration the hub would derive otherwise or refuse; ``path`` locates the field in its chunk."""

    def __init__(self, path: tuple[str | int, ...], message: str) -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class Exit:
    """The transition out of a visit: its choice, its target (a node id, or :data:`TERMINAL`), and when."""

    choice: str
    to: str
    at: datetime


@dataclass(frozen=True)
class Visit:
    """One stay at a node, holding lease epoch ``epoch``; the transition out of it carries that epoch. Visits take
    ascending epochs, ``n`` for visit ``n`` until bounces that take their own are placed between them."""

    epoch: int
    node: GraphNode
    owner: str
    entered: datetime
    exit: Exit | None
    #: The transition into the first visit away from the graph's entry node has no origin.
    arrives_without_origin: bool = False
    #: The step of ``history`` this visit declares, ``None`` for the current node.
    step: int | None = None


@dataclass(frozen=True)
class Timeline:
    minted: datetime
    visits: tuple[Visit, ...]
    #: When the chunk reached :data:`TERMINAL`, for a ``done`` chunk.
    ended: datetime | None = None
    #: The instant the chunk's relative times are read against.
    anchor: datetime = _EPOCH

    def resolve(self, value: str) -> datetime:
        return instant(value, self.anchor, ())

    @property
    def current(self) -> Visit | None:
        return self.visits[-1] if self.visits else None


def instant(value: str, anchor: datetime, path: tuple[str | int, ...]) -> datetime:
    try:
        return resolve_fixture_instant(value, anchor)
    except ValueError:
        raise TimelineRefusal(path, f"invalid time {value!r}") from None


def status_facts(chunk: Chunk, anchor: datetime) -> list[tuple[tuple[str | int, ...], datetime]]:
    """Every dated fact of the chunk's status, each with its path in the chunk."""
    facts: list[tuple[tuple[str | int, ...], datetime]] = []
    if isinstance(chunk, Paused):
        facts.append((("paused", "at"), instant(chunk.paused.at, anchor, ("paused", "at"))))
    elif isinstance(chunk, Stopped):
        facts.append((("stopped", "at"), instant(chunk.stopped.at, anchor, ("stopped", "at"))))
    elif isinstance(chunk, NeedsHuman):
        facts.append((("escalation", "at"), instant(chunk.escalation.at, anchor, ("escalation", "at"))))
        if chunk.takeover is not None:
            facts.append((("takeover", "at"), instant(chunk.takeover.at, anchor, ("takeover", "at"))))
    for position, question in enumerate(questions_of(chunk)):
        path = ("questions", position, "at")
        facts.append((path, instant(question.at, anchor, path)))
        if question.answer is not None:
            path = ("questions", position, "answer", "at")
            facts.append((path, instant(question.answer.at, anchor, path)))
    return facts


def history_instants(chunk: Chunk, anchor: datetime) -> list[datetime]:
    return [instant(step.at, anchor, ("history", index, "at")) for index, step in enumerate(chunk.history)]


def landing_instants(chunk: Chunk, anchor: datetime) -> list[datetime]:
    """Each merged pull request's declared ``at``."""
    return [
        instant(pull.at, anchor, ("pull_requests", index, "at"))
        for index, pull in enumerate(chunk.pull_requests)
        if pull.state == "merged" and pull.at is not None
    ]


def delivery_instants(chunk: Chunk, anchor: datetime) -> list[datetime]:
    """The delivery facts the chunk is minted no later than: each bounce, and each merged pull request's ``at``."""
    found = [instant(bounce.at, anchor, ("bounces", index, "at")) for index, bounce in enumerate(chunk.bounces)]
    return found + landing_instants(chunk, anchor)


def is_dated(chunk: Chunk) -> bool:
    """Whether the chunk declares any instant of its own; an undated chunk is minted when the apply allows."""
    return (
        bool(chunk.history)
        or bool(chunk.bounces)
        or any(pull.state == "merged" and pull.at is not None for pull in chunk.pull_requests)
        or chunk.minted is not None
        or isinstance(chunk, Paused | Stopped | NeedsHuman | WaitingOnHuman)
        or bool(questions_of(chunk))
    )


def questions_of(chunk: Chunk) -> Sequence[Question]:
    """The questions the chunk declares, on a status that carries them."""
    return chunk.questions if isinstance(chunk, WaitingOnHuman | Running) else ()


def question_instants(question: Question, anchor: datetime) -> tuple[datetime, datetime | None]:
    asked = instant(question.at, anchor, ("questions", "at"))
    answered = None if question.answer is None else instant(question.answer.at, anchor, ("questions", "answer", "at"))
    return asked, answered


def _node(structure: GraphStructure, name: str, path: tuple[str | int, ...]) -> GraphNode:
    node = structure.node(name)
    if node is None:
        raise TimelineRefusal(path, f"node {name} is not a node of graph {structure.name}")
    return node


def _leading(structure: GraphStructure, node: GraphNode, target: str) -> list[str]:
    """The names of ``node``'s choices whose edge leads to the node named ``target``."""
    edges = {edge.choice_id: edge for edge in structure.edges_from(node.node_id)}
    return [
        name
        for name, choice_id in node.choices
        if choice_id in edges
        and edges[choice_id].target_kind in ("node", "done")
        and edges[choice_id].to_node_name == target
    ]


def choose(
    structure: GraphStructure,
    node: GraphNode,
    target: str,
    declared: str | None,
    path: tuple[str | int, ...],
) -> str:
    """The choice out of ``node`` toward ``target``: the declared one, which must lead there, else the only one that
    does."""
    names = [name for name, _ in node.choices]
    leading = _leading(structure, node, target)
    if declared is not None:
        if declared not in names:
            raise TimelineRefusal((*path, "choice"), f"choice {declared} is not a choice of node {node.name}")
        if declared not in leading:
            raise TimelineRefusal((*path, "choice"), f"choice {declared} of node {node.name} does not lead to {target}")
        return declared
    if not leading:
        raise TimelineRefusal(path, f"no choice of node {node.name} leads to {target}")
    if len(leading) > 1:
        raise TimelineRefusal(
            path, f"choices {', '.join(leading)} of node {node.name} all lead to {target}; name one as choice"
        )
    return leading[0]


def visited_nodes(chunk: Chunk) -> list[str]:
    nodes = [step.node for step in chunk.history]
    if chunk.node is not None:
        nodes.append(chunk.node)
    return nodes


def claimed_shape(chunk: Chunk, structure: GraphStructure) -> Chunk:
    """The chunk as its visits are read: a paused or stopped chunk no runner claimed, parked at the graph's entry
    node, has not moved, so it has no visit."""
    node = None if chunk.node is None else structure.node(chunk.node)
    if (
        isinstance(chunk, Paused | Stopped)
        and chunk.runner is None
        and not chunk.history
        and node is not None
        and node.node_id == structure.entry_node_id
    ):
        return chunk.model_copy(update={"node": None})
    return chunk


def build_timeline(chunk: Chunk, structure: GraphStructure, anchor: datetime, minted: datetime | None) -> Timeline:
    """The chunk's visits on ``structure``, refusing what the hub would derive otherwise.

    A step's ``at`` is when its visit began, left when the next begins. The current node is entered a second after the
    last step, else at its status's earliest fact or ``anchor``, or its earliest landing if sooner. ``minted`` defaults
    to the chunk's declared mint, else its first dated fact; the current node of a chunk with no dated fact is entered a
    second after its declared mint."""
    entries: list[tuple[str, datetime, int | None]] = []
    stamps = history_instants(chunk, anchor)
    for index, step in enumerate(chunk.history):
        entries.append((step.node, stamps[index], index))
        if index and stamps[index] <= stamps[index - 1]:
            raise TimelineRefusal(("history", index, "at"), "history times must strictly ascend")
    facts = status_facts(chunk, anchor)
    declared = None if chunk.minted is None else instant(chunk.minted, anchor, ("minted",))
    first = min([*stamps, *(at for _, at in facts), *delivery_instants(chunk, anchor)], default=None)
    if declared is not None and first is not None and declared > first:
        raise TimelineRefusal(("minted",), "a chunk cannot be minted after its first dated fact")
    if chunk.node is not None:
        if stamps:
            entered = stamps[-1] + STEP
        else:
            base = min(at for _, at in facts) if facts else anchor if declared is None else declared + STEP
            entered = min([base, *landing_instants(chunk, anchor)])
        entries.append((chunk.node, entered, None))
    if minted is not None:
        start = minted
    elif declared is not None:
        start = declared
    else:
        start = first if first is not None else anchor
    visits: list[Visit] = []
    owned = chunk.runner
    for position, (name, entered, step) in enumerate(entries):
        path = ("history", step, "node") if step is not None else ("node",)
        node = _node(structure, name, path)
        if node.executor == "hub":
            owner = HUB
        elif owned is None:
            raise TimelineRefusal(path, f"a visit at runner node {name} needs a runner")
        else:
            owner = owned
        last = position == len(entries) - 1
        leaving: Exit | None = None
        if not last:
            after, at, after_step = entries[position + 1]
            target = _node(structure, after, ("history", after_step, "node") if after_step is not None else ("node",))
            choice = choose(structure, node, after, chunk.history[step].choice if step is not None else None, path)
            leaving = Exit(choice, target.node_id, at)
        elif isinstance(chunk, Done):
            choice = choose(structure, node, TERMINAL, chunk.history[step].choice if step is not None else None, path)
            leaving = Exit(choice, TERMINAL, entered + STEP)
        visits.append(
            Visit(
                position + 1,
                node,
                owner,
                entered,
                leaving,
                arrives_without_origin=position == 0 and node.node_id != structure.entry_node_id,
                step=step,
            )
        )
    ended: datetime | None = None
    if isinstance(chunk, Done):
        last_exit = visits[-1].exit if visits else None
        ended = last_exit.at if last_exit is not None else start
    return Timeline(start, tuple(visits), ended, anchor)


def answers(chunk: WaitingOnHuman) -> Sequence[Question]:
    return [question for question in chunk.questions if question.answer is not None]
