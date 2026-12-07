"""Read what the env holds for the activity kind: its chunk ledger rows and store rows, the tenant's configuration,
effective graphs, and runners, and the forge's issues."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Protocol, cast

from ..domain.fixture.activity.held import FACT_TABLES, HeldChunk, Names, held_chunk
from ..domain.fixture.activity.self_runner import (
    RUNNER_STORE,
    SELF,
    SelfRunner,
    SelfRunnerReader,
    SelfRunnerUnavailable,
)
from ..domain.fixture.activity.snapshot import (
    HUB_SOURCE,
    ActivitySnapshot,
    HeldRunner,
    References,
    hub_item_chunks,
    issue_ids,
)
from ..domain.fixture.backlog import ForgeItem, SeedResult
from ..domain.fixture.graph_structure import GraphStructure
from ..domain.fixture.persistence import LedgerEntry, ReadFixtureStore

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC).isoformat()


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
            "decisions": {"decision_id", "submitted_at", "imposed_by_runner_id"},
            "chunk_pause_facts": {"paused", "set_at", "set_by"},
            "route_created": {"runner_id", "seq"},
            "route_released": {"seq"},
            "artifacts": {"name", "node_name", "data", "seq"},
            "chunk_work_refs": {"source", "ref"},
        }.items()
    },
    "chunk_dependencies": ("dependent_chunk_id", {"dependent_chunk_id", "prerequisite_chunk_id", "released_at"}),
}


class ProbeForge(Protocol):
    def seed_batch(self, items: Sequence[ForgeItem], *, check: bool) -> Sequence[SeedResult]: ...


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
        projects: Callable[[], Mapping[str, str]] = lambda: {},
        self_runner: Callable[[], SelfRunnerReader] | None = None,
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
        #: The env runner's id, once a snapshot resolves ``self``, so a held chunk's runner reads back as ``self``.
        self._self_id: str | None = None

    def _resolve_self(
        self, store: ReadFixtureStore, transcripts: bool
    ) -> tuple[SelfRunner | None, HeldRunner | None, str | None]:
        """What ``self`` resolves to in the tenant and what it serves, or why it resolves to nothing."""
        assert self._self_runner is not None
        reader = self._self_runner()
        try:
            identity = reader.identity()
        except SelfRunnerUnavailable as exc:
            return None, None, str(exc)
        self._self_id = identity.runner_id
        rows = store.query_keyed(
            "runner_registrations", "runner_id", {identity.runner_id}, {"projects", "gates", "registered_at"}
        )
        if not rows:
            return None, None, f"the env's runner {identity.runner_id} is not a runner of this tenant"
        if rows[0]["registered_at"] is None:
            return None, None, f"the env's runner {identity.runner_id} has not registered with the hub yet"
        served_ids = {str(cast(dict[str, object], item).get("project_id")) for item in _json(rows[0]["projects"])}
        ids = {slug: found for slug, found in self._projects().items() if found in served_ids}
        workspaces = {
            slug: workspace
            for slug, found in ids.items()
            if (workspace := identity.workspaces.get(slug) or identity.workspaces.get(found))
        }
        return (
            SelfRunner(identity.runner_id, workspaces, reader.transcripts_refusal() if transcripts else None),
            HeldRunner(frozenset(ids), frozenset(str(name) for name in _json(rows[0]["gates"]))),
            None,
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
        runners: dict[str, HeldRunner] = {}
        if runner_ids:
            for row in store.query_keyed(
                "runner_registrations", "runner_id", set(runner_ids), {"runner_id", "projects", "gates"}
            ):
                served = {str(cast(dict[str, object], item).get("entry")) for item in _json(row["projects"])}
                runners[runner_ids[str(row["runner_id"])]] = HeldRunner(
                    frozenset(served), frozenset(str(name) for name in _json(row["gates"]))
                )
        self_runner: SelfRunner | None = None
        refusal: str | None = None
        if SELF in references.runners:
            self_runner, served_by_self, refusal = self._resolve_self(store, references.transcripts)
            if served_by_self is not None:
                runners[SELF] = served_by_self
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
            urgencies=frozenset(str(item["slug"]) for item in _list(config, "urgencies")),
            default_urgency=str(settings.get("default_urgency") or "standard"),
            runners=runners,
            people=people,
            issues=issue_ids(self._ledger().values()),
            hub_items=frozenset(entry.key for entry in held if entry.kind == "hub_item"),
            hub_item_chunks=adoptable,
            self_runner=self_runner,
            self_refusal=refusal,
            mirrors=mirrors,
        )

    def held(self, chunk_ids: Collection[str]) -> Mapping[str, HeldChunk]:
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
        names = self._names(store, tenant, chunks, rows)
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
    ) -> Names:
        def keyed(table: str, column: str, keys: set[str], required: set[str]) -> list[Mapping[str, object]]:
            return store.query_keyed(table, column, keys, required) if keys else []

        def column_of(name: str) -> set[str]:
            return {str(row[name]) for row in chunks.values()}

        def slugs(table: str, column: str, keys: set[str]) -> dict[str, str]:
            return {str(row[column]): str(row["slug"]) for row in keyed(table, column, keys, {"slug"})}

        graph_ids = column_of("graph_id")
        sources = {str(row["source"]) for found in rows.values() for row in found.get("chunk_work_refs", ())}
        ledger = [
            entry
            for entry in self._ledger().values()
            if entry.store == "hub" and entry.tenant_id == tenant and entry.minted_id
        ]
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
            runners={
                **{str(entry.minted_id): entry.key for entry in ledger if entry.kind == "runner"},
                **({} if self._self_id is None else {self._self_id: SELF}),
            },
            chunks={str(entry.minted_id): entry.key for entry in ledger if entry.kind == "chunk"},
        )

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        """Probe every given issue in one forge request: sent as open, a differing state answers with the held one."""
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
        for result in self._forge().seed_batch(items, check=True):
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
