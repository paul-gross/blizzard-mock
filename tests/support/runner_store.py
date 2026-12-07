"""A sqlite store shaped like the runner's, with every column an apply's mirror writes or reads."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Boolean, Column, DateTime, Engine, Integer, MetaData, String, Table, insert, select
from sqlalchemy.types import TypeEngine

from blizzard_mock.mock_data.domain.fixture.activity.self_runner import sample_rows
from blizzard_mock.mock_data.domain.seeding import FACT_SEQUENCED_TABLES
from blizzard_mock.mock_data.internal.reflected_store import create_seed_engine

RUNNER = "rn_env"
_AT = datetime(2026, 6, 1, tzinfo=UTC)


def _kind(value: object) -> TypeEngine[Any]:
    if isinstance(value, datetime):
        return DateTime(timezone=True)
    if isinstance(value, bool):
        return Boolean()
    return Integer() if isinstance(value, int) else String()


def runner_store(path: Path, *, counters: bool = True) -> Engine:
    shapes: dict[str, dict[str, object]] = {}
    for row in sample_rows(_AT):
        shape = shapes.setdefault(row.table, {})
        for name, value in row.values.items():
            if value is not None or name not in shape:
                shape[name] = value
    shapes["takeover_ends"] = {"takeover_id": "", "ended_at": _AT}
    # Nullable columns no sample row happens to give a value.
    shapes["lease_closures"]["escalation_cause"] = ""
    shapes["transcript_segments"]["finalized_at"] = _AT
    engine = create_seed_engine(f"sqlite:///{path}")
    meta = MetaData()
    identity = Table(
        "runner_identity", meta, Column("id", Integer, primary_key=True), Column("runner_id", String, nullable=False)
    )
    for table, shape in shapes.items():
        columns = [Column(name, _kind(value)) for name, value in shape.items() if name != "seq"]
        if table in FACT_SEQUENCED_TABLES or table == "transcript_outbound_buffer":
            columns.append(Column("seq", Integer))
        Table(table, meta, Column("id", Integer, primary_key=True), Column("runner_id", String), *columns)
    if counters:
        Table("fact_counters", meta, Column("runner_id", String, primary_key=True), Column("last_seq", Integer))
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(identity).values(runner_id=RUNNER))
    return engine


def table_rows(engine: Engine, name: str) -> list[dict[str, object]]:
    table = Table(name, MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]
