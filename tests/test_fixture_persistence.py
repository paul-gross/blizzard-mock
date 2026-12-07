import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import httpx2 as httpx
import pytest
from sqlalchemy import Column, Engine, Integer, MetaData, String, Table, event, select, text

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Document, plan_application
from blizzard_mock.mock_data.domain.fixture.persistence import StoreBatch, StoreInputs
from blizzard_mock.mock_data.domain.fixture.runner_records import RunnersRecords
from blizzard_mock.mock_data.domain.fixture.runners import RunnersHandler
from blizzard_mock.mock_data.domain.schema_contract import SchemaDriftError
from blizzard_mock.mock_data.domain.seeding import SeedIntegrityError
from blizzard_mock.mock_data.internal.fixture_hub import read_hub_ids
from blizzard_mock.mock_data.internal.fixture_ledger import LedgerEntry, read_ledger, record_entries
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture
from blizzard_mock.mock_data.internal.fixture_persistence import write_fixture_batch
from blizzard_mock.mock_data.internal.fixture_runners import StoreRunnersReader
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore, create_seed_engine
from tests.support.round_trips import HTTPObserver, SQLObserver


def test_http_observer_records_actual_requests() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"projects": [{"slug": "one", "project_id": "p1"}]})

    observer = HTTPObserver(httpx.MockTransport(respond))
    assert read_hub_ids("http://hub", "tenant", {"project"}, transport=observer) == {("project", "one"): "p1"}
    assert observer.requests == [("GET", "/api/projects")]


def test_prepared_store_reuses_reflection_and_reads_latest_memberships(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    tenants = Table(
        "tenants", meta, Column("tenant_id", String, primary_key=True), Column("name", String, nullable=False)
    )
    membership = Table(
        "membership_facts",
        meta,
        Column("id", Integer, primary_key=True),
        Column("tenant_id", String, nullable=False),
        Column("user_id", String, nullable=False),
        Column("role", String, nullable=False),
    )
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(tenants.insert(), [{"tenant_id": "a", "name": "A"}, {"tenant_id": "b", "name": "B"}])
        conn.execute(
            membership.insert(),
            [
                {"id": 1, "tenant_id": "a", "user_id": "u", "role": "old"},
                {"id": 2, "tenant_id": "b", "user_id": "u", "role": "other"},
                {"id": 3, "tenant_id": "a", "user_id": "u", "role": "new"},
                {"id": 4, "tenant_id": "a", "user_id": "v", "role": "ignored"},
                {"id": 5, "tenant_id": "b", "user_id": "u", "role": "newer-other"},
            ],
        )
    store = ReflectedStore(engine, tenant="a").prepare()
    with SQLObserver(engine) as observed:
        result = store.query_latest_memberships()
        assert {str(row["user_id"]): row["role"] for row in result} == {"u": "new", "v": "ignored"}
        store.write([FactRow("membership_facts", {"id": 6, "tenant_id": "a", "user_id": "u", "role": "next"})])
    assert sum("SELECT name FROM sqlite_master" in sql for sql in observed.statements) == 1
    membership_reads = [sql for sql in observed.statements if "max(membership_facts.id)" in sql.lower()]
    assert len(membership_reads) == 1
    assert "WHERE membership_facts.tenant_id" in membership_reads[0]
    other = ReflectedStore(engine, tenant="b").query_latest_memberships()
    assert {str(row["user_id"]): row["role"] for row in other} == {"u": "newer-other"}
    engine.dispose()


def test_keyed_read_takes_one_query_per_key_batch_and_stays_in_its_tenant(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    Table("tenants", meta, Column("tenant_id", String, primary_key=True), Column("name", String, nullable=False))
    leases = Table(
        "leases",
        meta,
        Column("id", Integer, primary_key=True),
        Column("tenant_id", String, nullable=False),
        Column("chunk_id", String, nullable=False),
    )
    meta.create_all(engine)
    count = 2000
    with engine.begin() as conn:
        conn.execute(
            meta.tables["tenants"].insert(), [{"tenant_id": "a", "name": "A"}, {"tenant_id": "b", "name": "B"}]
        )
        conn.execute(
            leases.insert(),
            [{"id": n, "tenant_id": "a", "chunk_id": f"c{n}"} for n in range(count)]
            + [{"id": count, "tenant_id": "b", "chunk_id": "c0"}],
        )
    store = ReflectedStore(engine, tenant="a").prepare()
    with SQLObserver(engine) as observed:
        rows = store.query_keyed("leases", "chunk_id", [f"c{n}" for n in range(count)] + ["c0"], {"tenant_id"})
        none = store.query_keyed("leases", "chunk_id", [], set())
    reads = [sql for sql in observed.statements if "FROM leases" in sql]
    assert len(rows) == count
    assert {row["tenant_id"] for row in rows} == {"a"}
    assert set(rows[0]) == {"chunk_id", "tenant_id"}
    assert none == []
    assert len(reads) == 3
    with pytest.raises(SchemaDriftError):
        store.query_keyed("leases", "chunk_id", ["c1"], {"absent"})
    engine.dispose()


def test_batch_counter_reservation_rolls_back_and_advances_once(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'runner.db'}")
    meta = MetaData()
    counters = Table(
        "outbox_counters",
        meta,
        Column("runner_id", String, primary_key=True),
        Column("lane", String, primary_key=True),
        Column("last_seq", Integer, nullable=False),
    )
    buffer = Table(
        "outbound_buffer",
        meta,
        Column("runner_id", String, primary_key=True),
        Column("seq", Integer, primary_key=True),
        Column("kind", String, nullable=False),
    )
    meta.create_all(engine)
    store = ReflectedStore(engine).prepare()
    fact = FactRow("outbound_buffer", {"runner_id": "runner", "kind": "question"})
    bad = FactRow("outbound_buffer", {"runner_id": "runner", "kind": None})
    with pytest.raises(SeedIntegrityError):
        store.write([fact, bad])
    with engine.connect() as conn:
        assert conn.execute(select(counters)).all() == []
        assert conn.execute(select(buffer)).all() == []
    store.write([fact, fact])
    with pytest.raises(SeedIntegrityError):
        store.write([fact, fact, bad])
    with engine.connect() as conn:
        assert conn.execute(select(counters.c.last_seq)).scalar_one() == 2
        assert conn.execute(select(buffer.c.seq).order_by(buffer.c.seq)).scalars().all() == [1, 2]
    with SQLObserver(engine) as observed:
        store.write([fact, fact, fact])
    advances = [s for s in observed.statements if s.startswith("UPDATE outbox_counters SET last_seq=?")]
    assert len(advances) == 1
    with engine.connect() as conn:
        assert conn.execute(select(counters.c.last_seq)).scalar_one() == 5
        assert conn.execute(select(buffer.c.seq).order_by(buffer.c.seq)).scalars().all() == list(range(1, 6))
    engine.dispose()


def test_concurrent_batches_reserve_disjoint_counter_ranges(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'runner.db'}")
    meta = MetaData()
    counters = Table(
        "outbox_counters",
        meta,
        Column("runner_id", String, primary_key=True),
        Column("lane", String, primary_key=True),
        Column("last_seq", Integer, nullable=False),
    )
    buffer = Table(
        "outbound_buffer",
        meta,
        Column("runner_id", String, primary_key=True),
        Column("seq", Integer, primary_key=True),
        Column("kind", String, nullable=False),
    )
    meta.create_all(engine)
    barrier = Barrier(2)

    def write() -> None:
        store = ReflectedStore(engine).prepare()
        barrier.wait()
        store.write([FactRow("outbound_buffer", {"runner_id": "runner", "kind": "question"})] * 10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write) for _ in range(2)]
        for future in futures:
            future.result()
    with engine.connect() as conn:
        assert conn.execute(select(counters.c.last_seq)).scalar_one() == 20
        assert conn.execute(select(buffer.c.seq).order_by(buffer.c.seq)).scalars().all() == list(range(1, 21))
    engine.dispose()


def test_batch_lookup_reads_each_table_once_and_checks_before_read(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    Table("first", meta, Column("id", Integer, primary_key=True))
    Table("second", meta, Column("id", Integer, primary_key=True))
    meta.create_all(engine)
    selects: list[str] = []

    def observe(conn: object, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
        if statement.startswith(("SELECT first.", "SELECT second.")):
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    store = ReflectedStore(engine)
    assert store.query_tables({"first": {"id"}, "second": {"id"}}) == {"first": [], "second": []}
    assert len(selects) == 2
    selects.clear()
    with pytest.raises(SchemaDriftError):
        store.query_tables({"first": {"id"}, "second": {"missing"}})
    assert selects == []
    engine.dispose()


def test_batches_are_real_multirow_statements_and_preserve_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    table = Table(
        "things",
        meta,
        Column("id", Integer, primary_key=True),
        Column("value", String, server_default=text("'default'")),
    )
    meta.create_all(engine)
    statements: list[str] = []

    def observe(conn: object, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
        if statement.startswith("INSERT INTO things"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    monkeypatch.setattr("blizzard_mock.mock_data.internal.reflected_store._BATCH_PARAMETER_LIMIT", 4)
    rows = [FactRow("things", {"id": i, "value": str(i)}) for i in range(5)]
    rows += [FactRow("things", {"id": 5}), FactRow("things", {"id": 6, "value": None})]
    ReflectedStore(engine).write(rows)
    assert len(statements) == 5
    assert statements[0].count("), (") == 1
    with engine.connect() as conn:
        assert conn.execute(
            select(table.c.value).where(table.c.id.in_([5, 6])).order_by(table.c.id)
        ).scalars().all() == ["default", None]
    engine.dispose()


def test_batch_respects_connection_parameter_limit(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    Table("things", meta, Column("id", Integer, primary_key=True), Column("value", String))
    meta.create_all(engine)
    with engine.connect() as conn:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
    store = ReflectedStore(engine).prepare()
    store.query_tables({"things": {"id"}})
    with SQLObserver(engine) as observed:
        store.write([FactRow("things", {"id": i, "value": str(i)}) for i in range(5)])
    inserts = [sql for sql in observed.statements if sql.startswith("INSERT INTO things")]
    assert len(inserts) == 3
    assert max(sql.count("?") for sql in inserts) == 4
    engine.dispose()


@pytest.mark.parametrize("failure", ["pending", "committed"])
def test_failure_boundaries_leave_pending_ids_durable(tmp_path: Path, failure: str) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    table = Table("things", meta, Column("id", String, primary_key=True))
    meta.create_all(engine)
    entry = LedgerEntry("t", "thing", "one", "hub", "id1", None, "pending", "now")

    def fail() -> None:
        raise RuntimeError("injected")

    with pytest.raises(RuntimeError, match="injected"):
        write_fixture_batch(
            tmp_path,
            ReflectedStore(engine),
            StoreBatch([FactRow("things", {"id": "id1"})], [entry]),
            after_pending=fail if failure == "pending" else lambda: None,
            after_store_commit=fail if failure == "committed" else lambda: None,
        )
    assert read_ledger(tmp_path, "t")[("t", "thing", "one", "hub")] == entry
    with engine.connect() as conn:
        assert conn.execute(select(table.c.id)).scalars().all() == ([] if failure == "pending" else ["id1"])
    engine.dispose()


def test_store_failure_rolls_back_and_empty_batch_does_not_create_ledger(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    table = Table("things", meta, Column("id", String, primary_key=True))
    meta.create_all(engine)
    store = ReflectedStore(engine)
    write_fixture_batch(tmp_path, store, StoreBatch([], []))
    assert not (tmp_path / "fixtures").exists()
    entry = LedgerEntry("t", "thing", "one", "hub", "id1", None, "pending", "now")
    with pytest.raises(SeedIntegrityError):
        write_fixture_batch(tmp_path, store, StoreBatch([FactRow("things", {"id": "id1"})] * 2, [entry]))
    assert read_ledger(tmp_path, "t")[("t", "thing", "one", "hub")].state == "pending"
    with engine.connect() as conn:
        assert conn.execute(select(table.c.id)).scalars().all() == []
    write_fixture_batch(tmp_path, store, StoreBatch([FactRow("things", {"id": "id1"})], [entry]))
    assert read_ledger(tmp_path, "t")[("t", "thing", "one", "hub")].state == "done"
    engine.dispose()


def test_recovered_entries_are_acknowledged_without_store_access(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'never-created.db'}")
    entry = LedgerEntry("t", "thing", "one", "hub", "id1", None, "pending", "now")
    record_entries(tmp_path, [entry])
    with SQLObserver(engine) as observer:
        write_fixture_batch(tmp_path, ReflectedStore(engine).prepare(), StoreBatch([], [entry]))
    assert observer.statements == []
    assert not (tmp_path / "never-created.db").exists()
    assert read_ledger(tmp_path, "t")[("t", "thing", "one", "hub")].state == "done"
    engine.dispose()


_BLIZZARD = Path(os.environ.get("BLIZZARD_SOURCE") or Path(__file__).resolve().parents[2] / "blizzard")
_RUNNERS_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
_RUNNERS = """\
fixture: 1
kind: runners
name: fleet
hosts:
  - key: rack
    name: rack
    presence: online
    workspaces: [{workspace_id: ws, env_capacity: 2}]
    subscriptions: [{slug: max, name: Max, provider: anthropic}]
    usage_samples: [{subscription: max, at: -10m, windows: [{window: 5h, utilization_pct: 4.0, resets_at: +1h}]}]
    usage_misses: [{subscription: max, at: -5m, reason: credential_lapsed}]
runners:
"""
_RUNNER = """\
  - key: r{n}
    name: r{n}
    presence: online
    fleet_paused: {{at: -2h}}
    local_paused: {{at: -1h, reason: quiet}}
    retired: {{at: -3h}}
    capabilities: [{{harness_id: claude_code, version: 2.4.1, default: true}}]
    declining: [{{lever: utilization, subscription: own, detail: busy, until: +1h}}]
    subscriptions: [{{slug: own, name: Own, provider: openai}}]
    projects: [default]
    usage_samples: [{{subscription: own, at: -5m, windows: [{{window: 7d, utilization_pct: 9.5, resets_at: +2d}}]}}]
    usage_misses: [{{subscription: own, at: -4m, reason: endpoint_unreachable}}]
  - {{key: h{n}, name: h{n}, host: rack, presence: offline, subscription: max, agents: 1,
      bindings: [{{project: default, workspace: ws}}]}}
"""


def _hub_store(path: Path) -> Engine:
    """A store with the real hub schema, built from the sibling's own ``metadata``, holding one tenant."""
    python = _BLIZZARD / ".venv" / "bin" / "python"
    assert python.exists(), f"no sibling blizzard interpreter at {python}; `uv sync` it or set $BLIZZARD_SOURCE"
    url = f"sqlite:///{path}"
    build = (
        "import sys; from sqlalchemy import create_engine\n"
        "from blizzard.hub.store.schema import metadata\n"
        "metadata.create_all(create_engine(sys.argv[1]))\n"
    )
    subprocess.run([str(python), "-c", build, url], check=True, capture_output=True, timeout=120)
    engine = create_seed_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (tenant_id, name, created_at, created_by) VALUES ('ten_1', 't', :at, 'op')"),
            {"at": "2026-06-01 12:00:00"},
        )
    return engine


def _runners_plan(store: ReflectedStore, runtime: Path) -> ApplicationPlan:
    reader = StoreRunnersReader(
        instant=_RUNNERS_NOW,
        tenant=lambda: "ten_1",
        ledger=lambda: read_ledger(runtime, "ten_1"),
        store=lambda: store,
        projects=lambda: {"default": "proj_1"},
        cutoff=lambda: 300,
    )
    source = _RUNNERS + "".join(_RUNNER.format(n=n) for n in range(5))
    document = Document("runners.yaml", parse_fixture(source, "runners.yaml", {}))
    return plan_application([document], {"runners": RunnersHandler(reader)})


def _runners_batch(plan: ApplicationPlan, runtime: Path) -> StoreBatch:
    records = RunnersRecords()
    ledger = read_ledger(runtime, "ten_1")
    needs = records.entropy(plan.intentions, "ten_1", ledger)
    inputs = StoreInputs(
        "ten_1",
        _RUNNERS_NOW,
        {(need.kind, need.key): f"{need.id_prefix}_{need.key}" for need in needs if need.id_prefix},
        {(need.kind, need.key): f"hash-{need.key}" for need in needs if need.token},
        {("project", "default"): "proj_1"},
    )
    return records.compose(plan.intentions, ledger, inputs)


@pytest.mark.needs_blizzard
def test_runners_apply_in_one_insert_per_table_and_a_rerun_writes_nothing(tmp_path: Path) -> None:
    engine = _hub_store(tmp_path / "hub.db")
    store = ReflectedStore(engine, tenant="ten_1").prepare()
    first = _runners_plan(store, tmp_path)
    assert {item.action for item in first.intentions} == {"create"}
    with SQLObserver(engine) as observed:
        write_fixture_batch(tmp_path, store, _runners_batch(first, tmp_path))
    inserts = [sql.split()[2] for sql in observed.statements if sql.startswith("INSERT INTO")]
    assert sorted(inserts) == sorted(
        {
            "hosts",
            "host_external_usage",
            "host_external_usage_misses",
            "runner_registrations",
            "runner_pause_facts",
            "runner_local_pause_facts",
            "runner_lifecycle_facts",
            "runner_external_usage",
            "runner_external_usage_misses",
        }
    )
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM runner_registrations")).scalar_one() == 10
    assert {entry.state for entry in read_ledger(tmp_path, "ten_1").values()} == {"done"}
    ledger = (tmp_path / "fixtures" / "ledger.db").read_bytes()

    second = _runners_plan(store, tmp_path)
    assert second.differences == ()
    assert {item.action for item in second.intentions} == {"unchanged"}
    with SQLObserver(engine) as observed:
        write_fixture_batch(tmp_path, store, _runners_batch(second, tmp_path))
    assert not any(sql.startswith("INSERT") for sql in observed.statements)
    assert (tmp_path / "fixtures" / "ledger.db").read_bytes() == ledger
    engine.dispose()


@pytest.mark.needs_blizzard
def test_runners_read_only_each_runners_newest_brake_fact(tmp_path: Path) -> None:
    engine = _hub_store(tmp_path / "hub.db")
    store = ReflectedStore(engine, tenant="ten_1").prepare()
    write_fixture_batch(tmp_path, store, _runners_batch(_runners_plan(store, tmp_path), tmp_path))
    later = {"tenant_id": "ten_1", "set_at": "2026-06-01 12:00:00", "set_by": "op"}
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO runner_pause_facts (runner_id, paused, set_at, set_by, tenant_id)"
                " VALUES ('rn_r0', 0, :set_at, :set_by, :tenant_id)"
            ),
            later,
        )
        conn.execute(
            text(
                "INSERT INTO runner_lifecycle_facts (runner_id, retired, set_at, set_by, tenant_id)"
                " VALUES ('rn_r1', 0, :set_at, :set_by, :tenant_id)"
            ),
            later,
        )
    with SQLObserver(engine) as observed:
        plan = _runners_plan(store, tmp_path)
    assert {(d.key, d.field, d.env) for d in plan.differences} == {
        ("r0", "fleet_paused", None),
        ("r1", "retired", None),
    }
    fact_reads = [sql for sql in observed.statements if "max(runner_pause_facts.id)" in sql.lower()]
    assert len(fact_reads) == 1
    engine.dispose()
