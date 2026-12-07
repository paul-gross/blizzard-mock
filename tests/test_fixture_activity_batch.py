"""Writing N chunks, usage rows or events takes one insert per table per batch, however their statuses and deliveries
mix."""

import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table, select
from sqlalchemy.types import TypeEngine

from blizzard_mock.mock_data.domain.fixture.activity import ActivityRecords
from blizzard_mock.mock_data.domain.fixture.persistence import StoreBatch
from blizzard_mock.mock_data.domain.fixture.records import compose_store_batch
from blizzard_mock.mock_data.internal.fixture_backlog_writer import write_pulls
from blizzard_mock.mock_data.internal.fixture_ledger import read_ledger
from blizzard_mock.mock_data.internal.fixture_persistence import write_fixture_batch
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore, create_seed_engine
from tests.support.round_trips import SQLObserver
from tests.test_fixture_activity import fixture, plan
from tests.test_fixture_activity_delivery import delivery_reader
from tests.test_fixture_activity_records import inputs
from tests.test_fixture_activity_write import Forge

LIMIT = 60
KINDS = (
    "  - {{key: c{n}, work: [i{n}], status: not_ready}}",
    "  - {{key: c{n}, work: [i{n}], status: ready}}",
    "  - {{key: c{n}, work: [i{n}], status: running, node: build, runner: box}}",
    "  - {{key: c{n}, work: [i{n}], status: paused, paused: {{at: -1h, by: dana}}}}",
    "  - {{key: c{n}, work: [i{n}], status: stopped, stopped: {{at: -1h, by: dana}}}}",
    "  - {{key: c{n}, work: [i{n}], status: waiting_on_human, node: build, runner: box, questions: [{{text: Q}}]}}",
    "  - {{key: c{n}, work: [i{n}], status: needs_human, node: build, runner: box, "
    "escalation: {{cause: spend-cap, at: -1h}}}}",
    "  - {{key: c{n}, work: [i{n}], status: done, runner: box, history: [{{node: build, at: -3h}}, "
    "{{node: signoff, at: -2h}}, {{node: deliver, at: -1h}}]}}",
)


def column(name: str, value: object) -> Column[Any]:
    kind: TypeEngine[Any] = (
        DateTime(timezone=True)
        if isinstance(value, datetime)
        else Boolean()
        if isinstance(value, bool)
        else Integer()
        if isinstance(value, int)
        else String()
    )
    return Column(name, kind)


def test_each_table_takes_one_multi_row_insert_per_parameter_batch(tmp_path: Path) -> None:
    count = 24
    chunks = "\n".join(KINDS[n % len(KINDS)].format(n=n) for n in range(count)) + "\n"
    keys = [f"c{n}" for n in range(count)]
    state = inputs(
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in keys}},
        token_hashes={("chunk", key): f"hash_{key}" for key in keys},
        issue_ids={f"i{n}": f"o/r#{n}" for n in range(count)},
    )
    intentions = plan(fixture(chunks), issues={f"i{n}": f"o/r#{n}" for n in range(count)}).intentions
    batch = compose_store_batch((ActivityRecords(),), intentions, {}, state)
    assert_one_insert_per_table_per_batch(tmp_path, batch, keys)


#: Delivery in every shape the apply writes: an open and a merged pull request, bounces of their own and one shared.
DELIVERY_KINDS = (
    "  - {{key: c{n}, work: [i{n}], status: delivering, node: deliver, runner: box, "
    "pull_requests: [{{repo: r, branch: b{n}, state: open}}], bounces: [{{cause: conflict, at: -2h}}]}}",
    "  - {{key: c{n}, work: [i{n}], status: done, runner: box, history: [{{node: build, at: -3h}}, "
    "{{node: signoff, at: -150m}}, {{node: deliver, at: -2h}}], pull_requests: [{{repo: r, branch: b{n}, "
    "state: merged}}], bounces: [{{cause: failure, at: -170m}}]}}",
    "  - {{key: c{n}, work: [i{n}], status: needs_human, node: deliver, runner: box, "
    "escalation: {{cause: bounce-cap, at: -1m}}, pull_requests: [{{repo: r, branch: b{n}, state: open}}], "
    "bounces: [{bounces}]}}",
)


def test_delivery_rows_take_one_multi_row_insert_per_table_per_parameter_batch(tmp_path: Path) -> None:
    count = 18
    capped = ", ".join(f"{{cause: conflict, at: -{60 - minute}m}}" for minute in range(6))
    chunks = "\n".join(DELIVERY_KINDS[n % 3].format(n=n, bounces=capped) for n in range(count)) + "\n"
    keys = [f"c{n}" for n in range(count)]
    result = plan(fixture(chunks), delivery_reader(issues={f"i{n}": f"o/r#{n}" for n in range(count)}))
    written = write_pulls(result.intentions, lambda: Forge())
    state = inputs(
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in keys}},
        token_hashes={("chunk", key): f"hash_{key}" for key in keys},
        issue_ids={f"i{n}": f"o/r#{n}" for n in range(count)},
        pulls=written,
    )
    batch = compose_store_batch((ActivityRecords(),), result.intentions, {}, state)
    assert {"artifacts", "delivery_repo_landed", "chunk_bounces"} <= {row.table for row in batch.rows}
    assert_one_insert_per_table_per_batch(tmp_path, batch, keys)


def test_usage_rows_and_events_take_one_multi_row_insert_per_table_per_parameter_batch(tmp_path: Path) -> None:
    count = 48
    text = fixture(
        "  - {key: c0, work: [i0], status: running, node: build, runner: box, "
        f"usage: {{generate: {{every: 1h, for: {count}h, models: [m], cost_per_call: [0.1, 0.2]}}}}}}\n",
        "defaults: {graph: review-gated}\n"
        "events: [{kind: trace-export-failed, at: -1h}, {kind: trace-export-recovered, at: now}]\n"
        f"generate: {{count: {count}, over: 2d, severities: {{info: 0.6, warning: 0.3, critical: 0.1}}}}\n",
    )
    intentions = plan(text, issues={"i0": "o/r#0"}).intentions
    events = [item.key for item in intentions if item.kind == "event"]
    state = inputs(
        identities={
            ("runner", "box"): "rn_box",
            ("chunk", "c0"): "ch_c0",
            **{("event", key): f"evt_{index}" for index, key in enumerate(events)},
        },
        token_hashes={("chunk", "c0"): "hash_c0"},
        issue_ids={"i0": "o/r#0"},
    )
    batch = compose_store_batch((ActivityRecords(),), intentions, {}, state)
    tables = [row.table for row in batch.rows]
    assert (tables.count("usage_facts"), tables.count("event_log"), tables.count("hub_event_log")) == (count, count, 2)
    assert_one_insert_per_table_per_batch(tmp_path, batch, ["c0"])


def assert_one_insert_per_table_per_batch(tmp_path: Path, batch: StoreBatch, keys: list[str]) -> None:
    shapes: dict[str, dict[str, object]] = {}
    for row in batch.rows:
        shapes.setdefault(row.table, {}).update({k: v for k, v in row.values.items() if v is not None})
        for name in row.values:
            shapes[row.table].setdefault(name, "")
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    tenants = Table("tenants", meta, Column("tenant_id", String, primary_key=True), Column("name", String))
    for name, values in shapes.items():
        Table(
            name,
            meta,
            Column("row_id", Integer, primary_key=True),
            Column("tenant_id", String),
            *(column(k, v) for k, v in values.items()),
        )
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(tenants.insert(), {"tenant_id": "t", "name": "T"})
    store = ReflectedStore(engine, tenant="t").prepare()
    with engine.connect() as conn:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, LIMIT)
    with SQLObserver(engine) as observed:
        write_fixture_batch(tmp_path, store, batch)
    rows_by_table: dict[str, int] = {}
    for row in batch.rows:
        rows_by_table[row.table] = rows_by_table.get(row.table, 0) + 1
    for name, total in rows_by_table.items():
        width = len(shapes[name]) + 1  # the store stamps tenant_id
        per_insert = max(1, LIMIT // width)
        inserts = [sql for sql in observed.statements if sql.startswith(f"INSERT INTO {name} ")]
        assert len(inserts) == math.ceil(total / per_insert), name
    with engine.connect() as conn:
        held = conn.execute(select(meta.tables["chunks"].c.chunk_id)).scalars().all()
    assert sorted(held) == sorted(f"ch_{key}" for key in keys)
    assert all(entry.state == "done" for entry in read_ledger(tmp_path, "t").values())
    engine.dispose()
