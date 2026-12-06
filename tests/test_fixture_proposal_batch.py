"""Executed batch inserts for composed garden proposal facts."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Column, DateTime, ForeignKey, Integer, MetaData, String, Table, select

from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.garden_records import GardenRecords
from blizzard_mock.mock_data.domain.fixture.persistence import StoreInputs
from blizzard_mock.mock_data.domain.fixture.records import compose_store_batch
from blizzard_mock.mock_data.internal.fixture_ledger import read_ledger
from blizzard_mock.mock_data.internal.fixture_persistence import write_fixture_batch
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore, create_seed_engine
from tests.support.round_trips import SQLObserver

CONTRIBUTORS = (GardenRecords(),)


def test_proposals_and_closures_batch_after_pending_failure(tmp_path: Path) -> None:
    engine = create_seed_engine(f"sqlite:///{tmp_path / 'store.db'}")
    meta = MetaData()
    tenants = Table("tenants", meta, Column("tenant_id", String, primary_key=True), Column("name", String))
    proposals = Table(
        "garden_proposals",
        meta,
        Column("proposal_id", String, primary_key=True),
        Column("tenant_id", String, nullable=False),
        Column("project_id", String, nullable=False),
        Column("origin", String, nullable=False),
        Column("routine_name", String, nullable=False),
        Column("created_by", String),
        Column("class", String, nullable=False),
        Column("title", String, nullable=False),
        Column("body", String, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("source_artifact_id", String),
        Column("ref", String),
    )
    closures = Table(
        "garden_proposal_closures",
        meta,
        Column("id", Integer, primary_key=True),
        Column("proposal_id", String, ForeignKey("garden_proposals.proposal_id"), nullable=False, unique=True),
        Column("tenant_id", String, nullable=False),
        Column("closure", String, nullable=False),
        Column("reason", String),
        Column("closed_by", String, nullable=False),
        Column("closed_at", DateTime(timezone=True), nullable=False),
        Column("item_outcome", String),
        Column("source", String),
        Column("ref", String),
    )
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(tenants.insert(), {"tenant_id": "tenant", "name": "Tenant"})
    store = ReflectedStore(engine, tenant="tenant").prepare()
    with engine.connect() as conn:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 28)

    items = [
        Intention(
            "proposal",
            f"p{i}",
            "create",
            {
                "routine": "routine",
                "class": "quality",
                "at": "-2d",
                "title": f"Title {i}",
                "body": "Body",
                "closure": {"kind": "accepted", "item_outcome": "minted", "by": "alice", "at": "-1d"},
            },
            {"project_id": "project", "closure_actor_id": "user"},
        )
        for i in range(7)
    ]
    identities = {("proposal", f"p{i}"): f"gprop_{i}" for i in range(7)}
    initial = compose_store_batch(
        CONTRIBUTORS, items, {}, StoreInputs("tenant", datetime(2026, 1, 3, tzinfo=UTC), identities, {}, {})
    )

    def fail() -> None:
        raise RuntimeError("after pending")

    with pytest.raises(RuntimeError, match="after pending"):
        write_fixture_batch(tmp_path, store, initial, after_pending=fail)
    ledger = read_ledger(tmp_path, "tenant")
    assert all(entry.state == "pending" for entry in ledger.values())
    retry = compose_store_batch(
        CONTRIBUTORS, items, ledger, StoreInputs("tenant", datetime(2026, 2, 1, tzinfo=UTC), {}, {}, {})
    )
    assert retry.entries == initial.entries
    with SQLObserver(engine) as observed:
        write_fixture_batch(tmp_path, store, retry)

    for table, sizes in (
        ("garden_proposals", [2, 2, 2, 1]),
        ("garden_proposal_closures", [3, 3, 1]),
    ):
        inserts = [sql for sql in observed.statements if sql.startswith(f"INSERT INTO {table} ")]
        assert len(inserts) == len(sizes)
        assert [sql.count("), (") + 1 for sql in inserts] == sizes
        assert max(sql.count("?") for sql in inserts) <= 28
    with engine.connect() as conn:
        held = conn.execute(select(proposals).order_by(proposals.c.proposal_id)).mappings().all()
        closed = conn.execute(select(closures).order_by(closures.c.proposal_id)).mappings().all()
    assert [row["proposal_id"] for row in held] == list(identities.values())
    assert all(row["tenant_id"] == "tenant" and row["project_id"] == "project" for row in held)
    assert all(row["created_at"] == datetime(2026, 1, 1) for row in held)
    assert [row["proposal_id"] for row in closed] == list(identities.values())
    assert all(row["closed_by"] == "user" and row["closed_at"] == datetime(2026, 1, 2) for row in closed)
    assert all(row["source"] == "hub" for row in closed)
    assert [row["ref"] for row in closed] == list(identities.values())
    assert all(entry.state == "done" for entry in read_ledger(tmp_path, "tenant").values())
    engine.dispose()
