"""Read what the env holds for the activity kind: its chunk ledger rows and store rows, the tenant's configuration,
effective graphs, and runners, and the forge's issues."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Protocol, cast

from ..domain.facts import FactRow
from ..domain.fixture.activity.held import FACT_TABLES, HeldChunk, Names, held_chunk
from ..domain.fixture.activity.self_runner import (
    RUNNER_STORE,
    SELF,
    HeldMirror,
    SelfFacts,
    SelfRegistration,
    SelfRunnerReader,
    SelfRunnerUnavailable,
)
from ..domain.fixture.activity.snapshot import (
    HUB_SOURCE,
    UNSET_DEFAULT_GRAPH,
    ActivitySnapshot,
    HeldRunner,
    References,
    hub_item_chunks,
    issue_ids,
)
from ..domain.fixture.activity.usage_events import HeldEvent, event_detail
from ..domain.fixture.backlog import ForgeItem, SeedResult, pack
from ..domain.fixture.graph_structure import GraphStructure
from ..domain.fixture.persistence import LedgerEntry, ReadFixtureStore
from ..domain.hub.event_seed import EVENT_LOG_TABLE, HUB_EVENT_LOG_TABLE

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC).isoformat()


_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_create_tokens")
#: The columns of a held chunk's rows that name who acted, by user id once a person acted.
_ACTOR_COLUMNS = (("question_answers", "answered_by"), ("chunk_pause_facts", "set_by"), ("chunk_stopped", "stopped_by"))
_ANSWER = {"question_id", "answer", "answered_by", "answered_at"}

#: Each table a held chunk is read from: the column naming the chunk, and the columns read.
_FACTS: dict[str, tuple[str, set[str]]] = {
    **{table: ("chunk_id", {"chunk_id"}) for table in FACT_TABLES},
    **{
        table: ("chunk_id", {"chunk_id", *columns})
        for table, columns in {
            "chunk_promoted": {"promoted_at"},
            "chunk_demoted": {"demoted_at"},
            "chunk_completed": {"completed_at"},
            "chunk_stopped": {"stopped_at", "stopped_by"},
            "transitions": {"from_node_id", "to_node_id", "choice_name", "recorded_at", "epoch"},
            "chunk_migrations": {"landed_node_id", "recorded_at", "epoch"},
            "chunk_restarts": {"to_node_id", "recorded_at", "epoch"},
            "escalations": {"cause", "detail", "recorded_at"},
            "lease_facts": {"epoch", "runner_id", "minted_at"},
            "requeues": {"requeued_at"},
            "questions": {"question_id", "question", "options", "asked_at"},
            "answer_deliveries": {"question_id"},
            "decisions": {"decision_id", "submitted_at", "imposed_by_runner_id"},
            "chunk_pause_facts": {"paused", "set_at", "set_by"},
            "route_created": {"route_id", "runner_id", "seq"},
            "route_released": {"seq"},
            "artifacts": {"name", "node_id", "node_name", "kind", "data", "seq"},
            "chunk_bounces": {"cause", "recorded_at"},
            "chunk_work_refs": {"source", "ref"},
            "usage_facts": {"id", "node_id", "kind", "model", *_TOKENS, "cost_usd", "estimated_cost_usd"},
        }.items()
    },
    "chunk_dependencies": ("dependent_chunk_id", {"dependent_chunk_id", "prerequisite_chunk_id", "released_at"}),
}


def _instant(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


class ProbeForge(Protocol):
    def seed_batch(self, items: Sequence[ForgeItem], *, check: bool) -> Sequence[SeedResult]: ...

    def lookup(self, owner: str, name: str) -> object | None: ...


def _list(config: Mapping[str, object], name: str) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], config.get(name, []))


def _json(value: object) -> list[object]:
    return cast(list[object], json.loads(str(value))) if value else []


class StoreActivityReader:
    """An :class:`~..domain.fixture.activity.ActivityReader` over the apply's shared hub, store, and forge reads."""

    def __init__(
        self,
        *,
        instant: datetime,
        tenant: Callable[[], str | None],
        ledger: Callable[[], Mapping[tuple[str, str, str, str], LedgerEntry]],
        store: Callable[[], ReadFixtureStore],
        config: Callable[[], Mapping[str, object]],
        graphs: Callable[[frozenset[str]], Mapping[str, GraphStructure]],
        sources: Callable[[], Mapping[str, str]],
        forge: Callable[[], ProbeForge],
        projects: Callable[[], Mapping[str, str]],
        self_runner: Callable[[], SelfRunnerReader],
    ) -> None:
        self._instant = instant
        self._tenant = tenant
        self._ledger = ledger
        self._store = store
        self._config = config
        self._graphs = graphs
        self._sources = sources
        self._forge = forge
        self._projects = projects
        self._self_runner = self_runner

    def _self_facts(self, store: ReadFixtureStore, transcripts: bool) -> SelfFacts:
        reader = self._self_runner()
        try:
            identity = reader.identity()
        except SelfRunnerUnavailable as exc:
            return SelfFacts(unavailable=str(exc))
        rows = store.query_keyed(
            "runner_registrations", "runner_id", {identity.runner_id}, {"projects", "gates", "registered_at"}
        )
        registration = None
        if rows:
            served = {str(cast(dict[str, object], item).get("project_id")) for item in _json(rows[0]["projects"])}
            gates = frozenset(str(name) for name in _json(rows[0]["gates"]))
            registration = SelfRegistration(rows[0]["registered_at"] is not None, frozenset(served), gates)
        return SelfFacts(
            identity,
            registration=registration,
            project_ids=self._projects(),
            transcripts_refusal=reader.transcripts_refusal() if transcripts else None,
        )

    def snapshot(self, graphs: frozenset[str], references: References) -> ActivitySnapshot:
        tenant = self._tenant()
        if tenant is None:
            return ActivitySnapshot(self._instant, known=False)
        held = [entry for entry in self._ledger().values() if entry.store == "hub" and entry.tenant_id == tenant]
        chunks = {entry.key: entry for entry in held if entry.kind == "chunk" and entry.key in references.chunks}
        minted = hub_item_chunks(held, tenant)
        adoptable = {key: chunk for key, chunk in minted.items() if key in references.work}
        store = self._store()
        present = {
            str(row["chunk_id"])
            for row in store.query_keyed(
                "chunks", "chunk_id", {e.minted_id for e in chunks.values() if e.minted_id}, {"chunk_id"}
            )
        }
        config = self._config()
        runner_ids = {
            entry.minted_id: entry.key
            for entry in held
            if entry.kind == "runner" and entry.minted_id and entry.key in references.runners
        }
        person_ids = {
            entry.minted_id: entry.key
            for entry in held
            if entry.kind == "person" and entry.minted_id and entry.key in references.people
        }
        host_ids = {entry.key: entry.minted_id for entry in held if entry.kind == "host" and entry.minted_id}
        registrations = (
            store.query_keyed(
                "runner_registrations",
                "runner_id",
                set(runner_ids),
                {"runner_id", "projects", "gates", "bindings", "host_id"},
            )
            if runner_ids
            else []
        )
        wanted = {host_ids[key] for key in references.hosts if key in host_ids}
        wanted |= {str(row["host_id"]) for row in registrations if row["host_id"] is not None}
        claim_limits: dict[str, dict[str, int]] = {}
        if wanted:
            for row in store.query_keyed("hosts", "host_id", wanted, {"host_id", "workspaces", "registered_at"}):
                # A host that never connected has reported no limit.
                reported = [] if row["registered_at"] is None else _json(row["workspaces"])
                claim_limits[str(row["host_id"])] = {
                    str(item["workspace_id"]): int(cast(int, item.get("claim_limit", 1)))
                    for item in cast(list[dict[str, object]], reported)
                }
        runners: dict[str, HeldRunner] = {}
        for row in registrations:
            served = {str(cast(dict[str, object], item).get("entry")) for item in _json(row["projects"])}
            bindings = [cast(dict[str, object], item) for item in _json(row["bindings"])]
            runners[runner_ids[str(row["runner_id"])]] = HeldRunner(
                frozenset(served),
                frozenset(str(name) for name in _json(row["gates"])),
                {str(item.get("project")): str(item.get("workspace_id")) for item in bindings},
                claim_limits.get(str(row["host_id"]), {}),
            )
        self_facts = self._self_facts(store, references.transcripts) if SELF in references.runners else None
        mirrors = {
            entry.key: entry
            for entry in self._ledger().values()
            if entry.store == RUNNER_STORE
            and entry.tenant_id == tenant
            and entry.kind == "chunk"
            and entry.key in references.chunks
            and SELF in references.runners
        }
        people: dict[str, str] = {}
        if person_ids:
            for row in store.query_keyed("users", "id", set(person_ids), {"id", "username"}):
                people[person_ids[str(row["id"])]] = str(row["username"])
        settings = cast(dict[str, object], config.get("settings", {}))
        return ActivitySnapshot(
            self._instant,
            known=True,
            chunks=chunks,
            held=frozenset(present),
            graphs=self._graphs(graphs) if graphs else {},
            projects={
                str(item["slug"]): frozenset(str(name) for name in cast(list[object], item.get("sources", [])))
                for item in _list(config, "projects")
            },
            sources={str(item["slug"]): str(item.get("locator")) for item in _list(config, "work_sources")},
            repositories={
                str(item["slug"]): f"{item.get('owner')}/{item.get('repo')}" for item in _list(config, "repositories")
            },
            base_branches={
                str(item["slug"]): str(item["base_branch"])
                for item in _list(config, "repositories")
                if item.get("base_branch")
            },
            landing_policies={
                str(item["slug"]): str(item["landing_policy"])
                for item in _list(config, "repositories")
                if item.get("landing_policy")
            },
            project_repositories={
                str(item["slug"]): frozenset(str(name) for name in cast(list[object], item.get("repositories") or []))
                for item in _list(config, "projects")
            },
            repository_branches={
                str(item["slug"]): {
                    str(slug): str(branch)
                    for slug, branch in cast(dict[str, object], item.get("repository_branches") or {}).items()
                }
                for item in _list(config, "projects")
            },
            repository_forges={
                str(item["slug"]): str(item["forge"]) for item in _list(config, "repositories") if item.get("forge")
            },
            forge_bases={
                str(item["slug"]): str(item["api_base"]) for item in _list(config, "forges") if item.get("api_base")
            },
            urgencies=frozenset(str(item["slug"]) for item in _list(config, "urgencies")),
            default_urgency=str(settings.get("default_urgency") or "standard"),
            default_graph=str(settings.get("default_graph") or UNSET_DEFAULT_GRAPH),
            runners=runners,
            people=people,
            hosts={key: claim_limits.get(host_ids[key], {}) for key in references.hosts if key in host_ids},
            issues=issue_ids(self._ledger().values()),
            hub_items=frozenset(entry.key for entry in held if entry.kind == "hub_item"),
            hub_item_chunks=adoptable,
            self_facts=self_facts,
            mirrors=mirrors,
            events={entry.key: entry for entry in held if entry.kind == "event" and entry.key in references.events},
        )

    def held(self, chunk_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldChunk]:
        tenant = self._tenant()
        if tenant is None or not chunk_ids:
            return {}
        store = self._store()
        chunks = {
            str(row["chunk_id"]): row
            for row in store.query_keyed(
                "chunks", "chunk_id", set(chunk_ids), {"chunk_id", "graph_id", "project_id", "urgency_id"}
            )
        }
        if not chunks:
            return {}
        rows: dict[str, dict[str, list[Mapping[str, object]]]] = {key: {} for key in chunks}
        for table, (column, required) in sorted(_FACTS.items()):
            for row in store.query_keyed(table, column, set(chunks), required):
                rows[str(row[column])].setdefault(table, []).append(row)
        self._attach(store, rows, "questions", "question_id", "question_answers", _ANSWER)
        self._attach(store, rows, "decisions", "decision_id", "decision_resolutions", {"decision_id"})
        self._attach(store, rows, "route_created", "route_id", "route_environments", {"id", "environment_id"})
        names = self._names(store, tenant, chunks, rows, self_id)
        return {key: held_chunk(chunks[key], rows[key], names) for key in chunks}

    @staticmethod
    def _attach(
        store: ReadFixtureStore,
        rows: Mapping[str, dict[str, list[Mapping[str, object]]]],
        parent: str,
        column: str,
        table: str,
        required: set[str],
    ) -> None:
        """Put each chunk's rows of ``table``, keyed by the ids of its ``parent`` rows, beside them."""
        owners = {str(row[column]): chunk for chunk, found in rows.items() for row in found.get(parent, ())}
        if owners:
            for row in store.query_keyed(table, column, set(owners), required):
                rows[owners[str(row[column])]].setdefault(table, []).append(row)

    def _names(
        self,
        store: ReadFixtureStore,
        tenant: str,
        chunks: Mapping[str, Mapping[str, object]],
        rows: Mapping[str, Mapping[str, Sequence[Mapping[str, object]]]],
        self_id: str | None,
    ) -> Names:
        def keyed(table: str, column: str, keys: set[str], required: set[str]) -> list[Mapping[str, object]]:
            return store.query_keyed(table, column, keys, required) if keys else []

        def column_of(name: str) -> set[str]:
            return {str(row[name]) for row in chunks.values()}

        def slugs(table: str, column: str, keys: set[str]) -> dict[str, str]:
            return {str(row[column]): str(row["slug"]) for row in keyed(table, column, keys, {"slug"})}

        graph_ids = column_of("graph_id")
        sources = {str(row["source"]) for found in rows.values() for row in found.get("chunk_work_refs", ())}
        recorded = self._recorded(tenant)
        actors = {
            str(row[column])
            for found in rows.values()
            for table, column in _ACTOR_COLUMNS
            for row in found.get(table, ())
            if row[column] is not None
        }
        return Names(
            nodes={
                str(row["node_id"]): (str(row["name"]), str(row["executor"]))
                for row in keyed("graph_nodes", "graph_id", graph_ids, {"node_id", "name", "executor"})
            },
            graphs={
                str(row["graph_id"]): (str(row["name"]), str(row["entry_node_id"]))
                for row in keyed("graphs", "graph_id", graph_ids, {"name", "entry_node_id"})
            },
            projects=slugs("projects", "project_id", column_of("project_id")),
            urgencies=slugs("urgencies", "urgency_id", column_of("urgency_id")),
            sources=slugs("work_sources", "work_source_id", sources - {HUB_SOURCE}),
            runners={**recorded["runner"], **({} if self_id is None else {self_id: SELF})},
            chunks=recorded["chunk"],
            people={str(row["id"]): str(row["username"]) for row in keyed("users", "id", actors, {"id", "username"})},
        )

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        return self._self_runner().mirrors(leases)

    def validate_runner_rows(self, rows: Sequence[FactRow]) -> None:
        self._self_runner().validate_rows(rows)

    def _recorded(self, tenant: str) -> Mapping[str, Mapping[str, str]]:
        """The key an apply recorded each of the tenant's chunks and runners under, by its id, per kind."""
        found: dict[str, dict[str, str]] = {"chunk": {}, "runner": {}}
        for entry in self._ledger().values():
            if entry.store == "hub" and entry.tenant_id == tenant and entry.minted_id and entry.kind in found:
                found[entry.kind][str(entry.minted_id)] = entry.key
        return found

    def events(self, event_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldEvent]:
        tenant = self._tenant()
        if tenant is None or not event_ids:
            return {}
        details = {event_detail(event_id): event_id for event_id in event_ids}
        recorded = self._recorded(tenant)
        chunks = recorded["chunk"]
        runners = {**recorded["runner"], **({} if self_id is None else {self_id: SELF})}

        def named(names: Mapping[str, str], value: object) -> str | None:
            return None if value is None else names.get(str(value), str(value))

        store = self._store()
        found: dict[str, HeldEvent] = {}
        columns = {"kind", "message", "recorded_at"}
        for table, extra in ((EVENT_LOG_TABLE, {"chunk_id", "runner_id"}), (HUB_EVENT_LOG_TABLE, set[str]())):
            for row in store.query_keyed(table, "detail", set(details), columns | extra):
                found[details[str(row["detail"])]] = HeldEvent(
                    str(row["kind"]),
                    str(row["message"]),
                    _instant(row["recorded_at"]),
                    named(chunks, row.get("chunk_id")),
                    named(runners, row.get("runner_id")),
                )
        return found

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        """Probe every given issue, a batch per forge request: sent as open, a differing state answers with the held
        one."""
        items: list[ForgeItem] = [
            {
                "op": "issue",
                "key": key,
                "repo": ledger_id.rsplit("#", 1)[0],
                "title": "",
                "body": "",
                "labels": [],
                "author": "",
                "at": _EPOCH,
                "state": "open",
            }
            for key, ledger_id in issues.items()
        ]
        states: dict[str, str] = {}
        forge = self._forge()
        for batch in pack([(item,) for item in items]):
            for result in forge.seed_batch([item for group in batch for item in group], check=True):
                if not result.created:
                    states[result.key] = str(result.differs.get("state", "open"))
        return states

    def holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], Sequence[str]]:
        """The chunks whose work refs name each ``(source slug, ref)``, whatever state each is in."""
        tenant = self._tenant()
        if tenant is None or not refs:
            return {}
        ids = self._sources()
        wanted = {(ids[source], number): (source, number) for source, number in refs if source in ids}
        found: dict[tuple[str, str], list[str]] = {}
        for row in self._store().query_keyed(
            "chunk_work_refs", "ref", {number for _, number in wanted}, {"chunk_id", "source", "ref"}
        ):
            ref = wanted.get((str(row["source"]), str(row["ref"])))
            if ref is not None:
                found.setdefault(ref, []).append(str(row["chunk_id"]))
        return found

    def absent_repositories(self, repositories: Collection[str]) -> frozenset[str]:
        forge = self._forge()
        return frozenset(full for full in repositories if forge.lookup(*full.split("/", 1)) is None)

    def check_pulls(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]:
        return self._forge().seed_batch(items, check=True)
