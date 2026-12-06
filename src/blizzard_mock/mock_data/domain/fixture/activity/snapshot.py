"""What the env holds that an activity fixture's references and keys resolve against."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ..graph_structure import GraphStructure
from ..persistence import LedgerEntry
from .held import HeldChunk

#: The graph a chunk is minted on when neither it nor its fixture's defaults name one.
DEFAULT_GRAPH = "default-delivery"
#: The project and urgency a chunk takes when neither it nor its fixture's defaults name one.
DEFAULT_PROJECT = "default"
#: The work source every hub item belongs to.
HUB_SOURCE = "hub"


@dataclass(frozen=True)
class HeldRunner:
    """A runner the env holds: the project slugs it serves and the node names it imposes a gate at."""

    projects: frozenset[str]
    gates: frozenset[str]


@dataclass(frozen=True)
class ActivitySnapshot:
    """The tenant's records by the slug or key a fixture names them by.

    ``chunks`` holds the tenant's chunk ledger rows, and ``held`` the ids among them the store still holds.
    ``projects`` maps a project slug to the work sources linked to it, ``sources`` a work source slug to its locator,
    and ``repositories`` a repository slug to its ``owner/repo``. ``issues`` holds the ledger id of each issue an
    earlier apply wrote, and ``hub_items`` the keys of the hub items it posted. ``known`` is false for a tenant the
    apply has yet to create, whose graphs and runners are then unknown.
    """

    instant: datetime
    known: bool = True
    chunks: Mapping[str, LedgerEntry] = field(default_factory=dict[str, LedgerEntry])
    held: frozenset[str] = frozenset()
    graphs: Mapping[str, GraphStructure] = field(default_factory=dict[str, GraphStructure])
    projects: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    sources: Mapping[str, str] = field(default_factory=dict[str, str])
    repositories: Mapping[str, str] = field(default_factory=dict[str, str])
    urgencies: frozenset[str] = frozenset()
    default_urgency: str = "standard"
    runners: Mapping[str, HeldRunner] = field(default_factory=dict[str, HeldRunner])
    people: Mapping[str, str] = field(default_factory=dict[str, str])
    issues: Mapping[str, str] = field(default_factory=dict[str, str])
    hub_items: frozenset[str] = frozenset()
    #: The chunk the hub minted for each hub item an earlier apply posted, by the item's key.
    hub_item_chunks: Mapping[str, str] = field(default_factory=dict[str, str])


class ActivityReader(Protocol):
    """The reads an activity plan makes, each only when it has something to ask."""

    def snapshot(self, graphs: frozenset[str]) -> ActivitySnapshot:
        """The tenant's records, with the structure of each named effective graph."""
        ...

    def held(self, chunk_ids: Collection[str]) -> Mapping[str, HeldChunk]:
        """What each of the given chunks the store holds says of itself, one read per fact table and batch."""
        ...

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        """The forge's state, ``open`` or ``closed``, of each issue key given with its ledger id; one request."""
        ...

    def live_holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], str]:
        """The id of the live chunk holding each ``(work source slug, ref)`` given, for the refs some chunk holds."""
        ...
