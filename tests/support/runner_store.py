"""A sqlite store shaped like the runner's, with every column an apply's mirror writes or reads."""

import json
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
    shapes["runner_settings"] = {"revision": 0}
    shapes["runner_setting_entries"] = {"key": "", "value": "", "at_default": False}
    # Nullable columns no sample row happens to give a value.
    shapes["lease_closures"]["escalation_cause"] = ""
    shapes["transcript_segments"]["finalized_at"] = _AT
    shapes["outbound_buffer"]["acked_at"] = _AT
    engine = create_seed_engine(f"sqlite:///{path}")
    meta = MetaData()
    identity = Table(
        "runner_identity", meta, Column("id", Integer, primary_key=True), Column("runner_id", String, nullable=False)
    )
    for table, shape in shapes.items():
        columns = [Column(name, _kind(value)) for name, value in shape.items() if name != "seq"]
        if table in FACT_SEQUENCED_TABLES or table in {"outbound_buffer", "transcript_outbound_buffer"}:
            columns.append(Column("seq", Integer))
        Table(table, meta, Column("id", Integer, primary_key=True), Column("runner_id", String), *columns)
    if counters:
        Table("fact_counters", meta, Column("runner_id", String, primary_key=True), Column("last_seq", Integer))
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(identity).values(runner_id=RUNNER))
    return engine


def keep_settings(engine: Engine, **entries: object) -> None:
    """Give the runner a settings record holding ``entries``; ``None`` is a key at its default."""
    meta = MetaData()
    meta.reflect(engine)
    with engine.begin() as conn:
        conn.execute(insert(meta.tables["runner_settings"]).values(runner_id=RUNNER, revision=1))
        for key, value in entries.items():
            conn.execute(
                insert(meta.tables["runner_setting_entries"]).values(
                    runner_id=RUNNER,
                    key=key,
                    value=None if value is None else json.dumps(value),
                    at_default=value is None,
                )
            )


def table_rows(engine: Engine, name: str) -> list[dict[str, object]]:
    table = Table(name, MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]
