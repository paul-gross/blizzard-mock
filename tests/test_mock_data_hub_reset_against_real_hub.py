"""Guards that ``reset --store hub`` keeps every row a fresh, real ``blizzard-hub init`` wrote
(``blizzard-mock:unit-test``) — a synthetic schema cannot know what the hub's migrations seed.

Its reach is the ``init`` path only: what creating a further tenant writes, such as the
packaged graphs a reset deletes, is not seen here."""

from __future__ import annotations

import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import MetaData, create_engine, select, text

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.seeding import hub_reset_boundary
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore, create_seed_engine, hub_global_tables

#: Reads the sibling ``blizzard`` checkout's built hub binary; CI's sibling-less job deselects it.
pytestmark = pytest.mark.needs_blizzard

#: The same sibling-resolution convention as ``test_wire_parity.py``'s ``_BLIZZARD``.
_BLIZZARD = Path(os.environ.get("BLIZZARD_SOURCE") or Path(__file__).resolve().parents[2] / "blizzard")
_HUB_BIN = _BLIZZARD / ".venv" / "bin" / "blizzard-hub"


def _real_hub_store(tmp_path: Path) -> str:
    """The URL of a store a real ``blizzard-hub init`` scaffolded under ``tmp_path``."""
    assert _HUB_BIN.is_file(), (
        f"no real blizzard-hub binary at {_HUB_BIN} — this guard proves the reset against a REAL hub store, "
        "not a skip; `uv sync` the sibling blizzard worktree, or set $BLIZZARD_SOURCE to it"
    )
    hub_dir = tmp_path / "hub"
    # No ambient BZ_* (a feature env's BZ_HUB_DB_URL would send init at a live store).
    env = {key: value for key, value in os.environ.items() if not key.startswith("BZ_")}
    init = subprocess.run([str(_HUB_BIN), "init", str(hub_dir)], env=env, capture_output=True, text=True, timeout=120)
    assert init.returncode == 0, init.stderr
    return f"sqlite:///{hub_dir / 'data' / 'hub.db'}"


def _rows_by_table(url: str) -> dict[str, Counter[str]]:
    """Every table's rows, each rendered whole."""
    engine = create_engine(url)
    meta = MetaData()
    meta.reflect(bind=engine)
    with engine.connect() as conn:
        return {
            table.name: Counter(repr(tuple(row)) for row in conn.execute(select(table)).all())
            for table in meta.sorted_tables
        }


def test_reset_keeps_every_row_a_fresh_hub_init_wrote(tmp_path: Path) -> None:
    url = _real_hub_store(tmp_path)
    before = _rows_by_table(url)
    assert before["tenants"], "a fresh init seeds a tenant — an empty snapshot would prove nothing"

    result = CliRunner().invoke(cli, ["reset", "--store", "hub", "--url", url])
    assert result.exit_code == 0, result.output

    after = _rows_by_table(url)
    lost = {table: sum((rows - after[table]).values()) for table, rows in before.items() if rows - after[table]}
    assert not lost, (
        f"the reset dropped rows a fresh `blizzard-hub init` wrote, by table: {lost} — "
        "keep them in `domain/seeding.py`'s `hub_reset_boundary`"
    )
    assert after == before

    seeded = CliRunner().invoke(cli, ["create", "chunk", "--store", "hub", "--url", url, "--status", "running"])
    assert seeded.exit_code == 0, seeded.output


def test_env_reset_keeps_a_fresh_init_less_its_event_log_and_restarts_every_sequence(tmp_path: Path) -> None:
    """``reset_hub_env`` finds ``hub_event_log`` and ``work_item_sequence.next_ref`` on the real schema."""
    url = _real_hub_store(tmp_path)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO work_item_sequence (tenant_id, source, next_ref) SELECT tenant_id, 'hub', 7 FROM tenants")
        )
    before = _rows_by_table(url)
    assert before["hub_event_log"], "a fresh init logs a hub event — an empty log would prove nothing"

    ReflectedStore(create_seed_engine(url)).reset_hub_env(hub_reset_boundary(hub_global_tables()))

    after = _rows_by_table(url)
    assert not after["hub_event_log"]
    with engine.connect() as conn:
        assert list(conn.execute(text("SELECT DISTINCT next_ref FROM work_item_sequence")).scalars()) == [1]
    untouched = {"hub_event_log", "work_item_sequence"}
    assert {t: rows for t, rows in after.items() if t not in untouched} == {
        t: rows for t, rows in before.items() if t not in untouched
    }
