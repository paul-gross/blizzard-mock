"""The activity reader against the real hub schema: what it reads back of the rows the kind writes."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Boolean, DateTime, Engine, Integer, MetaData, Table, create_engine

from blizzard_mock.mock_data.domain.fixture.activity import ActivityRecords, References
from blizzard_mock.mock_data.domain.fixture.activity.held import HeldChunk, derive_status
from blizzard_mock.mock_data.domain.fixture.application import ApplicationRefusal
from blizzard_mock.mock_data.domain.fixture.records import compose_store_batch
from blizzard_mock.mock_data.internal.fixture_activity import StoreActivityReader
from blizzard_mock.mock_data.internal.fixture_ledger import read_ledger
from blizzard_mock.mock_data.internal.fixture_persistence import write_fixture_batch
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore
from tests.test_fixture_activity import NOW, Reader, fixture, plan, structure, world
from tests.test_fixture_activity_records import inputs
from tests.test_fixture_persistence import _hub_store  # pyright: ignore[reportPrivateUsage]

CHUNKS = """\
  - {key: a, work: [i1], status: ready}
  - {key: b, work: [i2], status: paused, node: build, runner: box, paused: {at: -1h, by: dana}, after: [a]}
  - key: c
    work: [i3]
    status: done
    runner: box
    node: deliver
    history:
      - {node: build, at: '2026-05-01T00:00:00Z', choice: built}
      - {node: signoff, at: '2026-05-02T00:00:00Z'}
    artifacts: [{name: notes, kind: asset, node: build, content: found it}]
  - key: d
    work: [i4]
    status: waiting_on_human
    node: build
    runner: box
    questions: [{text: "Which?", options: [x, y], answer: {text: x, by: dana, at: -1m}}, {text: "And?"}]
  - {key: e, work: [i5], status: needs_human, node: build, runner: box, escalation: {cause: spend-cap, at: -1m}}
  - {key: f, work: [i6], status: stopped, stopped: {at: -1h, by: dana}}
  - {key: g, work: [i7], status: waiting_on_human, node: signoff, runner: box, decision: {}}
"""
KEYS = "abcdefg"


def _insert(engine: Engine, table: str, **values: object) -> None:
    """One reference row, with every other required column filled by its type."""
    meta = MetaData()
    reflected = Table(table, meta, autoload_with=engine)
    for column in reflected.columns:
        if (
            column.name in values
            or column.nullable
            or column.server_default is not None
            or (column.primary_key and isinstance(column.type, Integer))
        ):
            continue
        kind = column.type
        values[column.name] = (
            NOW
            if isinstance(kind, DateTime)
            else 0
            if isinstance(kind, Integer)
            else False
            if isinstance(kind, Boolean)
            else "x"
        )
    with engine.begin() as conn:
        conn.execute(reflected.insert().values(**values))


def _world(**changes: Any) -> Any:
    issues = {f"i{n}": f"o/r#{n}" for n in range(1, 8)}
    return world(issues=issues, **changes)


@pytest.fixture
def written(tmp_path: Path) -> tuple[StoreActivityReader, dict[str, str]]:
    engine = _hub_store(tmp_path / "hub.db")
    tenant = {"tenant_id": "ten_1"}
    _insert(engine, "graphs", graph_id="gr_1", name="review-gated", entry_node_id="build", **tenant)
    for node in structure().nodes:
        _insert(
            engine,
            "graph_nodes",
            node_id=node.node_id,
            graph_id="gr_1",
            name=node.name,
            executor=node.executor,
            **tenant,
        )
    _insert(engine, "projects", project_id="pj", slug="default", **tenant)
    _insert(engine, "urgencies", urgency_id="ug", slug="standard", **tenant)
    _insert(engine, "forges", forge_id="fg", **tenant)
    _insert(engine, "work_sources", work_source_id="src", slug="gh", forge_id="fg", **tenant)
    _insert(engine, "runner_registrations", runner_id="rn_box", projects="[]", gates="[]", **tenant)
    store = ReflectedStore(engine, tenant="ten_1").prepare()
    reader = Reader(_world())
    intentions = plan(fixture(CHUNKS), reader).intentions
    state = inputs(
        tenant="ten_1",
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in KEYS}},
        token_hashes={("chunk", key): f"hash_{key}" for key in KEYS},
        graphs={"review-gated": replace(structure(), graph_id="gr_1")},
    )
    write_fixture_batch(tmp_path, store, compose_store_batch((ActivityRecords(),), intentions, {}, state))
    ledger = read_ledger(tmp_path, "ten_1")
    runner = ledger[("ten_1", "chunk", "a", "hub")]
    ledger[("ten_1", "runner", "box", "hub")] = replace(runner, kind="runner", key="box", minted_id="rn_box")
    adapter = StoreActivityReader(
        instant=NOW,
        tenant=lambda: "ten_1",
        ledger=lambda: ledger,
        store=lambda: store,
        config=lambda: {},
        graphs=lambda names: {},
        sources=lambda: {"gh": "src"},
        forge=lambda: pytest.fail("no forge read"),
        projects=lambda: {},
        self_runner=lambda: pytest.fail("no runner read"),
    )
    return adapter, {key: f"ch_{key}" for key in KEYS}


class _Held(Reader):
    """The planning fake, reading what is held from the real store."""

    def __init__(self, snapshot: Any, adapter: StoreActivityReader) -> None:
        super().__init__(snapshot)
        self.adapter = adapter

    def held(self, chunk_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldChunk]:
        return self.adapter.held(chunk_ids, self_id)

    def holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], Sequence[str]]:
        return self.adapter.holders(refs)


@pytest.mark.needs_blizzard
def test_every_chunk_the_kind_writes_reads_back_as_declared(
    written: tuple[StoreActivityReader, dict[str, str]],
) -> None:
    adapter, ids = written
    ledger = adapter.snapshot(frozenset(), References(chunks=frozenset(KEYS))).chunks
    result = plan(fixture(CHUNKS), _Held(_world(chunks=ledger, held=frozenset(ids.values())), adapter))
    assert result.differences == ()
    assert {item.action for item in result.intentions} == {"unchanged"}
    paused = adapter.held([ids["b"]], None)[ids["b"]]
    assert (derive_status(paused), paused.live_route, paused.runner) == ("paused", True, "box")


@pytest.mark.needs_blizzard
def test_the_snapshot_reads_only_the_referenced_chunks_and_a_ref_names_every_chunk_holding_it(
    written: tuple[StoreActivityReader, dict[str, str]],
) -> None:
    adapter, ids = written
    snapshot = adapter.snapshot(frozenset(), References(chunks=frozenset({"a"})))
    assert (set(snapshot.chunks), snapshot.held) == ({"a"}, frozenset({ids["a"]}))
    assert snapshot.runners == {}
    assert set(adapter.snapshot(frozenset(), References(runners=frozenset({"box"}))).runners) == {"box"}
    assert adapter.holders({("gh", "3"), ("gh", "99")}) == {("gh", "3"): [ids["c"]]}


@pytest.mark.needs_blizzard
def test_only_a_live_held_chunk_keeps_another_from_its_issue(
    written: tuple[StoreActivityReader, dict[str, str]],
) -> None:
    adapter, ids = written

    def claim(issue: str) -> str:
        chunk = f"  - {{key: x, work: [{issue}], status: ready}}\n"
        [item] = plan(fixture(chunk), _Held(_world(), adapter)).intentions
        return item.action

    with pytest.raises(ApplicationRefusal, match=f"held by live chunk {ids['a']}"):
        claim("i1")
    assert (claim("i3"), claim("i6")) == ("create", "create")  # held by the done and the stopped chunk


@pytest.mark.needs_blizzard
def test_a_held_chunk_reads_every_fact_an_operator_or_the_hub_may_add_and_completion_frees_its_issue(
    written: tuple[StoreActivityReader, dict[str, str]], tmp_path: Path
) -> None:
    adapter, ids = written
    engine = create_engine(f"sqlite:///{tmp_path / 'hub.db'}")
    for table in (
        "chunk_demoted",
        "chunk_stopped",
        "chunk_completed",
        "transitions",
        "chunk_migrations",
        "chunk_restarts",
        "escalations",
        "requeues",
        "chunk_pause_facts",
        "route_released",
    ):
        _insert(engine, table, chunk_id=ids["a"], tenant_id="ten_1")
    assert derive_status(adapter.held([ids["a"]], None)[ids["a"]]) == "done"
    chunk = "  - {key: x, work: [i1], status: ready}\n"
    [item] = plan(fixture(chunk), _Held(_world(), adapter)).intentions
    assert item.action == "create"
