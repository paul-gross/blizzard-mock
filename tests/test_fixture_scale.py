"""One apply of the whole 100-chunk scale world: its round trips to each store table, the ledger, the forge and the hub
grow with its rows only in whole batches."""

import math
import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan
from blizzard_mock.mock_data.domain.fixture.backlog import BATCH_ITEMS
from blizzard_mock.mock_data.domain.fixture.graph_structure import GraphStructure
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_forge import FixtureForge
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot
from blizzard_mock.mock_data.internal.reflected_store import create_seed_engine
from tests.forge_world import forge
from tests.support.forge_bridge import ForgeBridge
from tests.support.round_trips import HTTPObserver, SQLObserver
from tests.test_fixture_activity_records import GRAPH

WORLD = Path(__file__).resolve().parents[1] / "fixtures" / "scale"
INSTANT = datetime(2026, 3, 1, tzinfo=UTC)
CHUNKS = 100

#: The round trips a table or a service may take beyond one per batch of its rows: the reads of planning and of the
#: write phase, and a config record's own acknowledgement.
CONSTANT = 8

#: The most rows the narrowest-batched store insert here carries, so a bound on it holds for every table.
STORE_BATCH = 50

#: The hub store as far as this world reads and writes it: each table's columns beside ``tenant_id``.
SCHEMA = {
    "answer_deliveries": "chunk_id question_id",
    "artifacts": "chunk_id name node_id node_name kind data seq",
    "chunk_bounces": "chunk_id cause recorded_at",
    "chunk_completed": "chunk_id completed_at",
    "chunk_demoted": "chunk_id demoted_at",
    "chunk_dependencies": "dependency_id dependent_chunk_id prerequisite_chunk_id declared_at declared_by released_at released_by",
    "chunk_migrations": "chunk_id landed_node_id recorded_at epoch",
    "chunk_pause_facts": "chunk_id paused set_at set_by",
    "chunk_promoted": "chunk_id promoted_at promoted_by",
    "chunk_restarts": "chunk_id to_node_id recorded_at epoch",
    "chunk_stopped": "chunk_id stopped_at stopped_by",
    "chunk_work_refs": "chunk_id source ref",
    "chunks": "chunk_id graph_id project_id urgency_id minted_at default_model default_effort default_harnesses",
    "decisions": "chunk_id decision_id submitted_at imposed_by_runner_id",
    "delivery_repo_landed": "chunk_id",
    "epoch_owners": "chunk_id",
    "escalations": "chunk_id cause detail recorded_at",
    "graph_nodes": "graph_id node_id name executor",
    "graphs": "graph_id name entry_node_id",
    "lease_facts": "chunk_id epoch runner_id minted_at",
    "membership_facts": "user_id role set_at set_by",
    "project_source_link_facts": "project_id work_source_id linked set_at",
    "projects": "project_id slug created_at",
    "question_answers": "question_id answer answered_by answered_at",
    "questions": "chunk_id question_id question options asked_at",
    "requeues": "chunk_id requeued_at",
    "route_created": "route_id chunk_id runner_id seq",
    "route_environments": "id route_id environment_id",
    "route_released": "chunk_id seq",
    "transitions": "chunk_id from_node_id to_node_id choice_name recorded_at epoch",
    "urgencies": "urgency_id slug",
    "usage_facts": "id chunk_id node_id kind model input_tokens output_tokens cache_read_tokens cache_create_tokens "
    "cost_usd estimated_cost_usd",
    "users": "id username display_name email created_at",
    "work_item_closures": "chunk_id",
    "work_sources": "work_source_id slug",
}


class Hub:
    """The tenant's configuration routes, counting each call the apply makes."""

    def __init__(self, forge_url: str, database: Path) -> None:
        self.database = database
        self.calls: Counter[str] = Counter()
        self.config: dict[str, Any] = {
            "version": 3,
            "forges": [{"slug": "mock", "kind": "github", "api_base": forge_url}],
            "credentials": [{"slug": "mock-forge", "forge": "mock"}],
            "work_sources": [],
            "repositories": [],
            "projects": [{"slug": "default"}],
            "urgencies": [{"slug": "standard"}],
        }

    def read(self, _url: str, tenant: str) -> HubSnapshot:
        self.calls["read"] += 1
        return HubSnapshot(tenant, self.config, self.config["credentials"], {})

    def ids(self, _url: str, _tenant: str, kinds: Collection[str]) -> dict[tuple[str, str], str]:
        self.calls["ids"] += 1
        sections = {"source": "work_sources", "repository": "repositories", "project": "projects"}
        sections |= {"urgency": "urgencies", "forge": "forges", "credential": "credentials"}
        return {
            (kind, record["slug"]): f"id_{kind}_{record['slug']}"
            for kind in kinds
            if kind in sections
            for record in self.config[sections[kind]]
        }

    def write(self, _url: str, _tenant: str, path: str, body: object) -> None:
        self.calls[path] += 1
        for section, records in cast(Mapping[str, object], body).items():
            if section != "version":
                self.config[section].extend(records)
        with sqlite3.connect(self.database) as db:
            for record in cast(Mapping[str, list[dict[str, str]]], body).get("work_sources", []):
                db.execute(
                    "INSERT INTO work_sources VALUES (?, ?, 'tenant')", (f"id_source_{record['slug']}", record["slug"])
                )
            for record in cast(Mapping[str, list[dict[str, str]]], body).get("projects", []):
                db.execute(
                    "INSERT INTO projects VALUES (?, ?, ?, 'tenant')",
                    (f"id_project_{record['slug']}", record["slug"], "2026-01-01 00:00:00.000000"),
                )

    def graphs(self, _url: str, _tenant: str, names: Collection[str]) -> dict[str, GraphStructure]:
        self.calls["graphs"] += 1
        return {name: replace(GRAPH, name=name) for name in names}


class Applies:
    """The scale world applied under one prefix to an in-process forge and a hub store, every round trip counted."""

    def __init__(self, tmp_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runtime = tmp_path
        self.http = HTTPObserver(ForgeBridge(client))
        forge_url = "http://127.0.0.1:4421"
        environment = FixtureEnvironment(
            {"BZ_FORGE_PORT": "4421"}, "http://127.0.0.1:1234", forge_url, tmp_path, tmp_path
        )
        self.hub = Hub(forge_url, tmp_path / "data" / "hub.db")
        (tmp_path / "data").mkdir()
        with sqlite3.connect(tmp_path / "data" / "hub.db") as db:
            db.execute("CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL)")
            db.execute("INSERT INTO tenants VALUES ('tenant', 'Tenant')")
            for table, columns in SCHEMA.items():
                typed = [f"{name} {'DATETIME' if name.endswith('_at') else 'TEXT'}" for name in columns.split()]
                if table != "users":
                    typed.append("tenant_id TEXT")
                if table == "membership_facts":
                    typed.append("id INTEGER PRIMARY KEY")
                db.execute(f"CREATE TABLE {table} ({', '.join(typed)})")
            db.execute("INSERT INTO urgencies VALUES ('id_urgency_standard', 'standard', 'tenant')")
            db.execute("INSERT INTO graphs VALUES (?, 'bas-dwf', ?, 'tenant')", (GRAPH.graph_id, GRAPH.entry_node_id))
            for node in GRAPH.nodes:
                db.execute(
                    "INSERT INTO graph_nodes VALUES (?, ?, ?, ?, 'tenant')",
                    (GRAPH.graph_id, node.node_id, node.name, node.executor),
                )
        self.engine = create_seed_engine(f"sqlite:///{tmp_path / 'data' / 'hub.db'}")

        def shared(_url: str) -> Engine:
            return self.engine

        monkeypatch.setattr(app, "create_seed_engine", shared)
        self.ledger_trips = 0
        connect = sqlite3.connect

        def counted(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
            self.ledger_trips += "ledger.db" in str(database)
            return connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", counted)

        def no_tenant(*_args: object) -> str:
            pytest.fail("apply without --tenant created a tenant")

        self.collaborators = app.Collaborators(
            lambda _env, _workspace: environment,
            lambda _url: [TenantRecord("tenant", "")],
            lambda _url: [],
            self.hub.read,
            self.hub.ids,
            no_tenant,
            self.hub.write,
            app.read_ledger,
            app.migrate_ledger,
            app.acknowledge,
            lambda env, url: FixtureForge(env, url, transport=self.http),
            read_graph_structures=self.hub.graphs,
        )

    def run(self) -> tuple[ApplicationPlan, list[str]]:
        self.http.requests.clear()
        self.hub.calls.clear()
        self.ledger_trips = 0
        with SQLObserver(self.engine) as sql:
            plan = app.apply_fixtures(
                [WORLD], "work", self.runtime, "s1-", now=lambda: INSTANT, collaborators=self.collaborators
            )
        return plan, sql.statements

    def rows(self, table: str) -> int:
        with sqlite3.connect(self.runtime / "data" / "hub.db") as db:
            return int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


@pytest.fixture
def applies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Applies]:
    with forge(tmp_path / "forge") as client:
        runtime = tmp_path / "hub"
        runtime.mkdir()
        yield Applies(runtime, client, monkeypatch)


def trips(statements: list[str]) -> Counter[tuple[str, str]]:
    """Each statement that reaches a table's rows, by verb and table; schema reflection reaches none."""
    found: Counter[tuple[str, str]] = Counter()
    for statement in statements:
        verb = statement.split(None, 1)[0]
        if verb in {"SELECT", "INSERT", "UPDATE", "DELETE"}:
            table = re.search(r'(?:FROM|INTO|UPDATE)\s+"?(\w+)', statement)
            assert table is not None, statement
            if table.group(1) in SCHEMA:
                found[(verb, table.group(1))] += 1
    return found


def bound(rows: int, batch: int) -> int:
    return math.ceil(rows / batch) + CONSTANT


def test_the_whole_world_takes_round_trips_by_the_batch_and_a_rerun_writes_nothing(applies: Applies) -> None:
    plan, statements = applies.run()

    assert not plan.differences
    created = Counter(item.kind for item in plan.intentions if item.action == "create")
    assert (created["issue"], created["chunk"]) == (CHUNKS, CHUNKS)
    assert (applies.rows("chunks"), applies.rows("chunk_work_refs")) == (CHUNKS, CHUNKS)
    counted = trips(statements)
    assert counted[("INSERT", "chunks")] >= 1
    for (verb, table), count in counted.items():
        assert count <= bound(applies.rows(table), STORE_BATCH), (verb, table, count)
    items = created["issue"] + created["label"]
    requests = Counter(applies.http.requests)
    assert requests[("POST", "/_seed/batch")] <= bound(2 * items, BATCH_ITEMS), requests
    assert sum(requests.values()) <= bound(2 * items, BATCH_ITEMS), requests
    assert sum(applies.hub.calls.values()) <= CONSTANT * 2, applies.hub.calls
    with sqlite3.connect(applies.runtime / "fixtures" / "ledger.db") as db:
        ledger_rows = int(db.execute("SELECT count(*) FROM fixture_keys").fetchone()[0])
    assert ledger_rows > 2 * CHUNKS
    assert applies.ledger_trips <= bound(ledger_rows, BATCH_ITEMS), applies.ledger_trips

    again, statements = applies.run()

    assert not again.differences
    assert not [item for item in again.intentions if item.action not in {"unchanged", "adopt"}]
    assert not [key for key in trips(statements) if key[0] != "SELECT"]
    assert applies.rows("chunks") == CHUNKS
    for (verb, table), count in trips(statements).items():
        assert count <= bound(applies.rows(table), STORE_BATCH), (verb, table, count)
    assert Counter(applies.http.requests)[("POST", "/_seed/batch")] <= bound(items, BATCH_ITEMS)
    assert not applies.hub.calls["/api/config/apply"]
    assert applies.ledger_trips == 1
