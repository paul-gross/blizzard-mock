"""What the env holds that an activity fixture's references and keys resolve against."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ...facts import FactRow
from ..backlog import ForgeItem, SeedResult
from ..graph_structure import GraphStructure
from ..persistence import LedgerEntry
from .held import HeldChunk
from .self_runner import HeldMirror, SelfFacts
from .usage_events import HeldEvent

#: The graph a chunk is minted on when neither it nor its fixture's defaults name one, and the tenant's settings name no
#: other default graph — the packaged triage graph's name.
DEFAULT_GRAPH = "default"
#: The packaged triage graph's name on a hub from before the ``default_graph`` setting, which always mints onto it.
UNSET_DEFAULT_GRAPH = "default-delivery"
#: The project and urgency a chunk takes when neither it nor its fixture's defaults name one.
DEFAULT_PROJECT = "default"
#: The work source every hub item belongs to.
HUB_SOURCE = "hub"


@dataclass(frozen=True)
class References:
    """The keys an apply's activity declarations name: its chunks and their prerequisites, work, runners, and people,
    and its events with the chunks and runners they name."""

    chunks: frozenset[str] = frozenset()
    work: frozenset[str] = frozenset()
    runners: frozenset[str] = frozenset()
    people: frozenset[str] = frozenset()
    #: Whether a declared chunk has a transcript, so session files need somewhere safe to go.
    transcripts: bool = False
    events: frozenset[str] = frozenset()
    #: The hosts a declared runner names that no declaration of this apply holds.
    hosts: frozenset[str] = frozenset()


def issue_ids(ledger: Iterable[LedgerEntry]) -> dict[str, str]:
    """The ledger id of each issue an apply has written, by key; the forge's issues belong to no tenant."""
    return {
        entry.key: entry.minted_id
        for entry in ledger
        if entry.tenant_id == "" and entry.kind == "issue" and entry.store == "forge" and entry.minted_id
    }


def hub_item_chunks(ledger: Iterable[LedgerEntry], tenant: str) -> dict[str, str]:
    """The chunk the hub minted for each of the tenant's posted hub items, by key."""
    return {
        entry.key: entry.minted_id
        for entry in ledger
        if entry.tenant_id == tenant
        and entry.kind == "hub_item"
        and entry.store == "hub"
        and entry.state == "done"
        and entry.minted_id
    }


@dataclass(frozen=True)
class HeldRunner:
    """A runner the env holds: the project slugs it serves, the node names it imposes a gate at, the workspace a
    hosted runner binds each project to, and its connected host's per-claim limit by workspace."""

    projects: frozenset[str]
    gates: frozenset[str]
    workspaces: Mapping[str, str] = field(default_factory=dict[str, str])
    claim_limits: Mapping[str, int] = field(default_factory=dict[str, int])


@dataclass(frozen=True)
class ActivitySnapshot:
    """The tenant's records by the slug or key a fixture names them by, ``runners`` and ``people`` only the referenced
    ones. ``known`` is false for a tenant the apply has yet to create, whose graphs and runners are then unknown."""

    instant: datetime
    known: bool = True
    #: The tenant's ledger rows of the referenced chunks.
    chunks: Mapping[str, LedgerEntry] = field(default_factory=dict[str, LedgerEntry])
    #: The ids among those chunks the store still holds.
    held: frozenset[str] = frozenset()
    graphs: Mapping[str, GraphStructure] = field(default_factory=dict[str, GraphStructure])
    #: The work sources linked to each project, by slug.
    projects: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    #: Each work source's locator, and each repository's ``owner/repo``, by slug.
    sources: Mapping[str, str] = field(default_factory=dict[str, str])
    repositories: Mapping[str, str] = field(default_factory=dict[str, str])
    #: Each repository's base branch and landing policy, by its slug.
    base_branches: Mapping[str, str] = field(default_factory=dict[str, str])
    landing_policies: Mapping[str, str] = field(default_factory=dict[str, str])
    #: The slugs of the repositories linked to each project, and the base branch each project overrides, by project.
    project_repositories: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    repository_branches: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, Mapping[str, str]])
    #: The forge record each repository lives on, by the repository's slug, and each forge record's ``api_base``.
    repository_forges: Mapping[str, str] = field(default_factory=dict[str, str])
    forge_bases: Mapping[str, str] = field(default_factory=dict[str, str])
    urgencies: frozenset[str] = frozenset()
    default_urgency: str = "standard"
    #: The graph the hub mints work ingested without one on — the tenant's ``default_graph`` setting.
    default_graph: str = DEFAULT_GRAPH
    runners: Mapping[str, HeldRunner] = field(default_factory=dict[str, HeldRunner])
    people: Mapping[str, str] = field(default_factory=dict[str, str])
    #: The per-claim limit by workspace of each referenced host, empty for one that never connected.
    hosts: Mapping[str, Mapping[str, int]] = field(default_factory=dict[str, Mapping[str, int]])
    #: The ledger id of each issue an earlier apply wrote, and the keys of the hub items one posted.
    issues: Mapping[str, str] = field(default_factory=dict[str, str])
    hub_items: frozenset[str] = frozenset()
    #: The chunk the hub minted for each hub item an earlier apply posted, by the item's key.
    hub_item_chunks: Mapping[str, str] = field(default_factory=dict[str, str])
    #: Set when the references name ``self`` in a known tenant.
    self_facts: SelfFacts | None = None
    #: The tenant's runner-store ledger rows of the referenced chunks, when they name ``self``.
    mirrors: Mapping[str, LedgerEntry] = field(default_factory=dict[str, LedgerEntry])
    #: The tenant's ledger rows of the referenced events, by key.
    events: Mapping[str, LedgerEntry] = field(default_factory=dict[str, LedgerEntry])


class ActivityReader(Protocol):
    """The reads an activity plan makes, each only when it has something to ask."""

    def snapshot(self, graphs: frozenset[str], references: References) -> ActivitySnapshot:
        """The tenant's records the references name, with the structure of each named effective graph."""
        ...

    def held(self, chunk_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldChunk]:
        """What each of the given chunks the store holds says of itself, one read per fact table and batch; the runner
        ``self_id`` names reads back as ``self``."""
        ...

    def events(self, event_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldEvent]:
        """The held event of each given id, found by its ``detail``; one read per event table and batch. The runner
        ``self_id`` names reads back as ``self``."""
        ...

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        """The forge's state, ``open`` or ``closed``, of each issue key given with its ledger id; one request."""
        ...

    def holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], Sequence[str]]:
        """The ids of the chunks naming each ``(work source slug, ref)`` given, for the refs some chunk names."""
        ...

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        """What the env runner holds of each lease id given with its chunk's session id."""
        ...

    def validate_runner_rows(self, rows: Sequence[FactRow]) -> None:
        """Refuse a runner store whose shape would not take ``rows``."""
        ...

    def absent_repositories(self, repositories: Collection[str]) -> frozenset[str]:
        """The given ``owner/repo`` names the forge does not hold yet; one lookup per repository."""
        ...

    def check_pulls(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]:
        """The forge's answer for each pull seed item, writing nothing; one request."""
        ...
