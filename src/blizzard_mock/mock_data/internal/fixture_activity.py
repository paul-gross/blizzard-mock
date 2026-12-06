"""Read what the env holds for the activity kind: its chunk ledger rows and store rows, the tenant's configuration,
effective graphs, and runners, and the forge's issues."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Protocol, cast

from ..domain.fixture.activity.held import FACT_TABLES, HeldChunk, held_chunk
from ..domain.fixture.activity.snapshot import ActivitySnapshot, HeldRunner
from ..domain.fixture.backlog import ForgeItem, SeedResult
from ..domain.fixture.graph_structure import GraphStructure
from ..domain.fixture.persistence import LedgerEntry, ReadFixtureStore
from .fixture_ledger import ENV_GLOBAL

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC).isoformat()
_TERMINAL = "done"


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
    ) -> None:
        self._instant = instant
        self._tenant = tenant
        self._ledger = ledger
        self._store = store
        self._config = config
        self._graphs = graphs
        self._sources = sources
        self._forge = forge

    def snapshot(self, graphs: frozenset[str]) -> ActivitySnapshot:
        tenant = self._tenant()
        if tenant is None:
            return ActivitySnapshot(self._instant, known=False)
        held = [entry for entry in self._ledger().values() if entry.store == "hub" and entry.tenant_id == tenant]
        chunks = {entry.key: entry for entry in held if entry.kind == "chunk"}
        store = self._store()
        present = {
            str(row["chunk_id"])
            for row in store.query_keyed(
                "chunks", "chunk_id", {e.minted_id for e in chunks.values() if e.minted_id}, {"chunk_id"}
            )
        }
        config = self._config()
        runner_ids = {entry.minted_id: entry.key for entry in held if entry.kind == "runner" and entry.minted_id}
        person_ids = {entry.minted_id: entry.key for entry in held if entry.kind == "person" and entry.minted_id}
        runners: dict[str, HeldRunner] = {}
        if runner_ids:
            for row in store.query_keyed(
                "runner_registrations", "runner_id", set(runner_ids), {"runner_id", "projects", "gates"}
            ):
                served = {str(cast(dict[str, object], item).get("entry")) for item in _json(row["projects"])}
                runners[runner_ids[str(row["runner_id"])]] = HeldRunner(
                    frozenset(served), frozenset(str(name) for name in _json(row["gates"]))
                )
        people: dict[str, str] = {}
        if person_ids:
            for row in store.query_keyed("users", "id", set(person_ids), {"id", "username"}):
                people[person_ids[str(row["id"])]] = str(row["username"])
        forge_held = [
            entry
            for entry in self._ledger().values()
            if entry.tenant_id == ENV_GLOBAL and entry.store == "forge" and entry.kind == "issue" and entry.minted_id
        ]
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
            issues={entry.key: str(entry.minted_id) for entry in forge_held},
            hub_items=frozenset(entry.key for entry in held if entry.kind == "hub_item"),
            hub_item_chunks={
                entry.key: entry.minted_id
                for entry in held
                if entry.kind == "hub_item" and entry.state == "done" and entry.minted_id
            },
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
        keys = set(chunks)
        columns: dict[str, set[str]] = {
            "chunk_promoted": {"chunk_id", "promoted_at"},
            "chunk_demoted": {"chunk_id", "demoted_at"},
            "chunk_stopped": {"chunk_id", "stopped_at"},
            "chunk_completed": {"chunk_id", "completed_at"},
            "transitions": {"chunk_id", "to_node_id", "recorded_at", "epoch"},
            "chunk_restarts": {"chunk_id", "to_node_id", "recorded_at", "epoch"},
            "escalations": {"chunk_id", "recorded_at"},
            "lease_facts": {"chunk_id", "epoch", "runner_id", "minted_at"},
            "requeues": {"chunk_id", "requeued_at"},
            "questions": {"chunk_id", "question_id"},
            "decisions": {"chunk_id", "decision_id"},
            "chunk_pause_facts": {"chunk_id", "paused", "set_at"},
            "route_created": {"chunk_id", "runner_id", "seq"},
            "route_released": {"chunk_id", "seq"},
        }
        rows: dict[str, dict[str, list[Mapping[str, object]]]] = {key: {} for key in keys}
        for table in sorted({*FACT_TABLES, *columns}):
            required = columns.get(table, {"chunk_id"})
            for row in store.query_keyed(table, "chunk_id", keys, required):
                rows[str(row["chunk_id"])].setdefault(table, []).append(row)
        questions = {str(row["question_id"]) for found in rows.values() for row in found.get("questions", ())}
        decisions = {str(row["decision_id"]) for found in rows.values() for row in found.get("decisions", ())}
        answered = frozenset(
            str(row["question_id"])
            for row in (
                store.query_keyed("question_answers", "question_id", questions, {"question_id"}) if questions else ()
            )
        )
        resolved = frozenset(
            str(row["decision_id"])
            for row in (
                store.query_keyed("decision_resolutions", "decision_id", decisions, {"decision_id"})
                if decisions
                else ()
            )
        )
        runner_keys = {
            entry.minted_id: entry.key
            for entry in self._ledger().values()
            if entry.store == "hub" and entry.tenant_id == tenant and entry.kind == "runner" and entry.minted_id
        }
        return {
            key: held_chunk(chunks[key], rows[key], runner_keys=runner_keys, answered=answered, resolved=resolved)
            for key in keys
        }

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

    def live_holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], str]:
        """The live chunk holding each ``(source slug, ref)``: the store's work refs of those numbers, minus the chunks
        that are stopped or have reached the terminal."""
        tenant = self._tenant()
        if tenant is None or not refs:
            return {}
        ids = self._sources()
        wanted = {(ids[source], number): (source, number) for source, number in refs if source in ids}
        store = self._store()
        rows = store.query_keyed(
            "chunk_work_refs", "ref", {number for _, number in wanted}, {"chunk_id", "source", "ref"}
        )
        held = {
            str(row["chunk_id"]): wanted[(str(row["source"]), str(row["ref"]))]
            for row in rows
            if (str(row["source"]), str(row["ref"])) in wanted
        }
        if not held:
            return {}
        stopped = {
            str(row["chunk_id"]) for row in store.query_keyed("chunk_stopped", "chunk_id", set(held), {"chunk_id"})
        }
        ended = {
            str(row["chunk_id"])
            for row in store.query_keyed("transitions", "chunk_id", set(held), {"chunk_id", "to_node_id"})
            if row["to_node_id"] == _TERMINAL
        }
        return {held[chunk]: chunk for chunk in held if chunk not in stopped and chunk not in ended}
