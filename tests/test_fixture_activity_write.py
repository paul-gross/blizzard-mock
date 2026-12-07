"""Writing an activity chunk's delivery: its pull requests sent to the forge a batch per request, then its commits,
markers, landings and bounces as store rows, each bounce at an epoch the hub would hold, read back unchanged."""

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import pytest

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import ActivityRecords
from blizzard_mock.mock_data.domain.fixture.activity.held import Names, held_chunk
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan
from blizzard_mock.mock_data.domain.fixture.backlog import BATCH_ITEMS, ForgeItem, SeedResult
from blizzard_mock.mock_data.domain.fixture.graph_structure import GraphStructure, structure_of_definition
from blizzard_mock.mock_data.domain.fixture.persistence import ForgePull, LedgerEntry
from blizzard_mock.mock_data.internal.fixture_backlog_writer import write_pulls
from tests.test_fixture_activity import GATED, NOW, Reader, fixture, held, plan, world
from tests.test_fixture_activity_delivery import DELIVERY, delivery_reader, refused_at
from tests.test_fixture_activity_records import GRAPH, inputs, table

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
BASE = "http://127.0.0.1:9000"


class Forge:
    """A forge that writes each pull request it is sent, answering a number, a branch head and a merged one's merge
    commit per key."""

    def __init__(self) -> None:
        self.sent: list[list[ForgeItem]] = []

    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> Sequence[SeedResult]:
        assert not check
        self.sent.append(list(items))
        return [
            SeedResult(
                str(item["key"]),
                True,
                40 + len(self.sent),
                {},
                f"sha-{item['key']}",
                f"merge-{item['key']}" if item["state"] == "merged" else None,
            )
            for item in items
        ]


def held_answers(written: Mapping[str, ForgePull]) -> dict[str, SeedResult]:
    """What the forge's check answers for pull requests it already holds as declared."""
    return {
        key: SeedResult(key, False, pull.number, {}, pull.head_sha, pull.merge_commit_sha)
        for key, pull in written.items()
    }


def compose(result: ApplicationPlan, written: Mapping[str, ForgePull] | None = None) -> list[FactRow]:
    keys = [item.key for item in result.intentions]
    state = inputs(
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in keys}},
        token_hashes={("chunk", key): f"hash_{key}" for key in keys},
        pulls=written or {},
    )
    return list(ActivityRecords().compose(result.intentions, {}, state).rows)


def written_by(result: ApplicationPlan, forge: Forge) -> dict[str, ForgePull]:
    return write_pulls(result.intentions, lambda: forge)


TWO_REPOSITORIES = (
    "  - key: c\n    work: [i1]\n    repositories: [r, w]\n    status: delivering\n    node: deliver\n"
    "    runner: box\n    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests:\n"
    "      - {repo: r, branch: feat, state: merged, at: -90m}\n      - {repo: w, branch: feat, state: open}\n"
)


def test_a_delivering_chunk_holds_each_commit_its_pr_markers_and_the_merged_repositorys_landing() -> None:
    result = plan(fixture(TWO_REPOSITORIES), delivery_reader())
    forge = Forge()
    written = written_by(result, forge)
    rows = compose(result, written)
    commits = [row for row in table(rows, "artifacts") if row["kind"] == "git_commit"]
    assert [(row["name"], row["repo"], row["forge"], row["data"], row["node_name"]) for row in commits] == [
        ("o/r", "o/r", f"{BASE}/o/r.git", "feat:sha-c/o/r", "signoff"),
        ("o/w", "o/w", f"{BASE}/o/w.git", "feat:sha-c/o/w", "signoff"),
    ]
    markers = {row["name"]: row for row in table(rows, "artifacts") if row["kind"] == "asset"}
    assert json.loads(str(markers["delivery-pr/o/w/41"]["data"])) == {
        "repo": "o/w",
        "number": 41,
        "url": f"{BASE}/o/w/pull/41",
    }
    assert "delivery-pr/o/r/41" in markers
    assert (markers["merged/o/r"]["data"], markers["merged/o/r"]["node_name"]) == ("merge-c/o/r", "deliver")
    assert "merged/o/w" not in markers
    [landed] = table(rows, "delivery_repo_landed")
    assert landed == {
        "chunk_id": "ch_c",
        "repo": "o/r",
        "commit_hash": "merge-c/o/r",
        "repository_id": None,
        "landed_at": NOW - 90 * MINUTE,
    }
    [closure] = table(rows, "work_item_closures")
    assert (closure["outcome"], closure["reason"], closure["recorded_at"]) == (
        "skipped",
        "no closer bound for source",
        landed["landed_at"],
    )
    assert not table(rows, "close_intents")
    assert not table(rows, "route_released")


def test_a_landing_dated_before_an_undeclared_land_visit_enters_that_visit_by_then() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    repositories: [r, w]\n    status: delivering\n    node: deliver\n"
        "    runner: box\n    pull_requests:\n"
        "      - {repo: r, branch: feat, state: merged, at: -3h}\n      - {repo: w, branch: feat, state: open}\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    rows = compose(result, written_by(result, Forge()))
    [landed] = table(rows, "delivery_repo_landed")
    [route] = table(rows, "route_created")
    markers = {row["name"]: row for row in table(rows, "artifacts")}
    assert landed["landed_at"] == route["created_at"] == NOW - 3 * HOUR
    assert markers["merged/o/r"]["node_name"] == "deliver"


def test_a_merged_pull_request_the_forge_names_no_merge_commit_for_writes_no_landing() -> None:
    result = plan(fixture(TWO_REPOSITORIES), delivery_reader())
    written = {key: pull._replace(merge_commit_sha=None) for key, pull in written_by(result, Forge()).items()}
    with pytest.raises(ValueError, match="no merge commit for merged pull request c/o/r"):
        compose(result, written)


def test_a_declared_commit_takes_its_pull_requests_head_and_no_second_commit_is_added() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
        "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n"
        "    artifacts: [{name: work, kind: git_commit, node: build, repo: r, branch: feat}]\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    rows = compose(result, written_by(result, Forge()))
    commits = [row for row in table(rows, "artifacts") if row["kind"] == "git_commit"]
    assert [(row["name"], row["node_name"], row["data"]) for row in commits] == [("work", "build", "feat:sha-c/o/r")]


def test_n_pull_requests_take_one_check_and_one_write_request_per_batch_and_a_rerun_only_the_checks() -> None:
    count = BATCH_ITEMS + 1
    chunks = "".join(
        f"  - {{key: c{index}, work: [i1], status: done, history: [{{node: deliver, at: -1h}}], "
        f"pull_requests: [{{repo: r, branch: b{index}, state: merged}}]}}\n"
        for index in range(count)
    )
    reader = delivery_reader()
    first = plan(fixture(chunks), reader)
    forge = Forge()
    written = written_by(first, forge)
    assert len(reader.checked) == len(forge.sent) == math.ceil(count / BATCH_ITEMS)
    assert sum(len(batch) for batch in forge.sent) == count
    again = delivery_reader()
    again.pulls = held_answers(written)
    rerun = plan(fixture(chunks), again)
    rewritten = Forge()
    assert written_by(rerun, rewritten) == {}
    assert len(again.checked) == math.ceil(count / BATCH_ITEMS) and rewritten.sent == []


def test_an_apply_stopped_after_the_forge_write_finishes_with_the_same_head_and_no_second_pull_request() -> None:
    result = plan(fixture(TWO_REPOSITORIES), delivery_reader())
    written = written_by(result, Forge())
    first = compose(result, written)
    reader = delivery_reader()
    reader.pulls = held_answers(written)
    rerun = plan(fixture(TWO_REPOSITORIES), reader)
    forge = Forge()
    assert written_by(rerun, forge) == {} and forge.sent == []
    again = compose(rerun)
    assert [row for row in again if row.table == "artifacts"] == [row for row in first if row.table == "artifacts"]


def epochs(rows: list[FactRow]) -> tuple[list[tuple[int, object]], list[int], int]:
    """Each bounce's epoch and time, every lease epoch, and the epoch of the live route's visit."""
    bounces = sorted((cast(int, row["epoch"]), row["recorded_at"]) for row in table(rows, "chunk_bounces"))
    leases = [cast(int, row["epoch"]) for row in table(rows, "lease_facts")]
    [route] = table(rows, "route_created")
    standing = [
        cast(int, row["epoch"]) for row in table(rows, "lease_facts") if row["minted_at"] == route["created_at"]
    ]
    return bounces, leases, max(standing)


def assert_ascending(bounces: list[tuple[int, Any]], leases: list[int], standing: int) -> None:
    """Each bounce has an epoch of its own, ascending with its time, and the visit the chunk stands at the newest."""
    assert len({epoch for epoch, _ in bounces}) == len(bounces)
    assert [at for _, at in bounces] == sorted(at for _, at in bounces)
    assert len(leases) == len(set(leases)) and standing == max(leases)
    assert all(epoch <= standing for epoch, _ in bounces)


def test_bounces_without_history_take_their_own_epochs_before_the_visit_the_chunk_stands_at() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n"
        "    bounces: [{cause: failure, at: -1h}, {cause: conflict, at: -2h}]\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    rows = compose(result, written_by(result, Forge()))
    bounces, leases, standing = epochs(rows)
    assert bounces == [(1, NOW - 2 * HOUR), (2, NOW - HOUR)]
    assert (sorted(leases), standing) == ([1, 2, 3], 3)
    assert_ascending(bounces, leases, standing)
    assert [row["runner_id"] for row in table(rows, "lease_facts") if row["epoch"] in (1, 2)] == ["hub", "hub"]
    assert not [row for row in table(rows, "transitions") if row["epoch"] in (1, 2)]
    envelope = json.loads(str(table(rows, "chunk_bounces")[0]["envelope"]))
    assert envelope["action"] == {"name": "land", "choice": "conflict", "log_artifact": None}
    assert [item["pr"]["number"] for item in envelope["unlanded"]] == [41]


def test_bounces_amid_history_share_the_land_visit_they_left_and_the_rest_fall_between_visits_by_date() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n    history:\n"
        "      - {node: build, at: -6h}\n      - {node: signoff, at: -5h}\n"
        "      - {node: deliver, at: -4h, choice: conflict}\n      - {node: build, at: -3h}\n"
        "      - {node: signoff, at: -150m}\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n    bounces:\n"
        "      - {cause: conflict, at: -210m}\n      - {cause: checks, at: -330m}\n"
        "      - {cause: poll-timeout, at: -140m}\n"
    )
    graph = {"deliver": {"choices": {"checks": {"to": "build"}}}}
    result = plan(fixture(chunk), delivery_reader(graphs={"review-gated": extended(graph)}))
    rows = compose_on(result, written_by(result, Forge()), extended(graph))
    bounces, leases, standing = epochs(rows)
    transitions = {row["from_node_id"]: row["epoch"] for row in table(rows, "transitions") if row["choice_name"]}
    # build 1, checks bounce 2, signoff 3, deliver 4 (left by conflict, shared), build 5, signoff 6,
    # poll-timeout bounce 7, and the deliver visit the chunk stands at, entered after it, 8.
    assert bounces == [(2, NOW - 330 * MINUTE), (4, NOW - 210 * MINUTE), (7, NOW - 140 * MINUTE)]
    assert transitions["deliver"] == 4
    assert sorted(leases) == [1, 2, 3, 4, 5, 6, 7, 8] and standing == 8
    assert_ascending(bounces, leases, standing)
    timed_out = json.loads(str(table(rows, "chunk_bounces")[-1]["envelope"]))
    assert timed_out["action"] is None and "poll_timeout" in timed_out["diagnostic"]


def extended(choices: Mapping[str, Mapping[str, Any]]) -> GraphStructure:
    """The test graph with more choices out of its nodes."""
    nodes = {name: dict(body) for name, body in cast(dict[str, dict[str, Any]], GATED["nodes"]).items()}
    for name, extra in choices.items():
        judgement = dict(nodes[name]["judgement"])
        judgement["choices"] = {**judgement["choices"], **extra["choices"]}
        nodes[name]["judgement"] = judgement
    found = structure_of_definition({**GATED, "nodes": nodes})
    assert found is not None
    return found


def compose_on(result: ApplicationPlan, written: Mapping[str, ForgePull], graph: GraphStructure) -> list[FactRow]:
    keys = [item.key for item in result.intentions]
    state = inputs(
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in keys}},
        token_hashes={("chunk", key): f"hash_{key}" for key in keys},
        pulls=written,
        graphs={"review-gated": replace(graph, graph_id="gr_1")},
    )
    return list(ActivityRecords().compose(result.intentions, {}, state).rows)


def test_a_bounce_cap_chunks_last_bounce_shares_its_escalations_epoch_and_the_rest_come_before_its_visit() -> None:
    listed = ", ".join(f"{{cause: conflict, at: -{60 - minute}m}}" for minute in range(6))
    chunk = (
        "  - key: c\n    work: [i1]\n    status: needs_human\n    node: deliver\n    runner: box\n"
        "    escalation: {cause: bounce-cap, at: -1m}\n"
        f"    pull_requests: [{{repo: r, branch: feat, state: open}}]\n    bounces: [{listed}]\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    rows = compose(result, written_by(result, Forge()))
    bounces, leases, standing = epochs(rows)
    assert [epoch for epoch, _ in bounces] == [1, 2, 3, 4, 5, 6]
    assert standing == 6 and sorted(leases) == [1, 2, 3, 4, 5, 6]
    assert_ascending(bounces, leases, standing)
    [escalation] = table(rows, "escalations")
    assert escalation["epoch"] == 6


@pytest.mark.parametrize(
    "chunk",
    [
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: needs_human\n    node: deliver\n    runner: box\n"
            "    escalation: {cause: spend-cap, at: -2h}\n"
            "    bounces:\n      - {cause: conflict, at: -1h}\n",
            id="after-escalation",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: done\n    runner: box\n"
            "    history: [{node: build, at: -4h}, {node: signoff, at: -3h}, {node: deliver, at: -2h}]\n"
            "    bounces:\n      - {cause: conflict, at: -1h}\n",
            id="after-done",
        ),
    ],
)
def test_a_bounce_dated_after_the_fact_that_ends_its_chunks_visits_is_refused_at_its_line(chunk: str) -> None:
    refused_at(chunk, "cause: conflict", "a bounce is dated no later than")


def test_a_written_chunk_reads_back_with_nothing_to_report() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    repositories: [r, w]\n    status: delivering\n    node: deliver\n"
        "    runner: box\n    history:\n"
        "      - {node: build, at: '2026-06-01T06:00:00Z'}\n      - {node: signoff, at: '2026-06-01T07:00:00Z'}\n"
        "      - {node: deliver, at: '2026-06-01T08:00:00Z', choice: conflict}\n"
        "      - {node: build, at: '2026-06-01T09:00:00Z'}\n      - {node: signoff, at: '2026-06-01T10:00:00Z'}\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}, {repo: w, branch: feat, state: open}]\n"
        "    artifacts:\n      - {name: work, kind: git_commit, node: build, repo: r, branch: feat}\n"
        "      - {name: notes, kind: asset, node: build, content: found it}\n    bounces:\n"
        "      - {cause: conflict, at: '2026-06-01T08:30:00Z'}\n      - {cause: failure, at: '2026-06-01T06:30:00Z'}\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    written = written_by(result, Forge())
    rows = compose(result, written)
    by_table: dict[str, list[Mapping[str, object]]] = {}
    for row in rows:
        by_table.setdefault(row.table, []).append(row.values)
    [minted] = by_table.pop("chunks")
    names = Names(
        nodes={node.node_id: (node.name, node.executor) for node in GRAPH.nodes},
        graphs={"gr_1": ("review-gated", GRAPH.entry_node_id)},
        projects={"pj": "default"},
        urgencies={"ug": "standard"},
        sources={"src": "gh"},
        runners={"rn_box": "box"},
    )
    held = held_chunk(minted, by_table, names)
    assert {(item.kind, item.hub) for item in held.artifacts[2:]} == {("git_commit", False), ("asset", True)}
    assert held.entered[:5] == tuple(NOW.replace(hour=hour) for hour in (6, 7, 8, 9, 10))
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_c", None, "done", NOW.isoformat())
    reader = Reader(world(**{**DELIVERY, "chunks": {"c": entry}, "held": frozenset({"ch_c"})}))
    reader.chunks = {"ch_c": held}
    reader.pulls = held_answers(written)
    again = plan(fixture(chunk), reader)
    assert [(item.key, item.action) for item in again.intentions] == [("c", "unchanged")]
    assert again.differences == ()


def test_a_held_chunk_reports_a_bounce_of_another_cause_or_time() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n"
        "    bounces: [{cause: conflict, at: '2026-06-01T08:00:00Z'}]\n"
    )
    result = plan(fixture(chunk), delivery_reader())
    rows = compose(result, written_by(result, Forge()))
    assert table(rows, "chunk_bounces")[0]["cause"] == "conflict"
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    for bounces, field in (
        (((("failure", NOW.replace(hour=8))),), "bounces"),
        ((("conflict", NOW.replace(hour=9)),), "bounces.0.at"),
    ):
        reader = Reader(world(**{**DELIVERY, "chunks": {"c": entry}, "held": frozenset({"ch_1"})}))
        reader.chunks = {"ch_1": held(bounces=bounces, node="deliver", hub_node=True, live_route=True, runner="box")}
        reader.pulls = {"c/o/r": SeedResult("c/o/r", False, 1, {}, "abc")}
        found = plan(fixture(chunk), reader).differences
        assert [difference.field for difference in found] == [field]


def rows_of(chunk: str, **changes: Any) -> list[FactRow]:
    result = plan(fixture(chunk), delivery_reader())
    written = written_by(result, Forge())
    keys = [item.key for item in result.intentions]
    state = inputs(
        identities={("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in keys}},
        token_hashes={("chunk", key): f"hash_{key}" for key in keys},
        pulls=written,
        **changes,
    )
    return list(ActivityRecords().compose(result.intentions, {}, state).rows)


STANDING = "    status: delivering\n    node: deliver\n    runner: box\n"


@pytest.mark.parametrize("bounces", ["[{cause: conflict, at: -6h}]", "[]"])
def test_a_chunk_is_minted_at_its_earliest_bounce_or_landing(bounces: str) -> None:
    chunk = (
        f"  - key: c\n    work: [i1]\n    repositories: [r, w]\n{STANDING}    pull_requests:\n"
        f"      - {{repo: r, branch: feat, state: merged, at: {'-5h' if bounces != '[]' else '-6h'}}}\n"
        f"      - {{repo: w, branch: feat, state: open}}\n    bounces: {bounces}\n"
    )
    [minted] = table(rows_of(chunk), "chunks")
    assert minted["minted_at"] == NOW - 6 * HOUR


def test_a_chunk_dated_only_by_a_bounce_is_minted_before_its_project_not_at_its_sources_later_link() -> None:
    chunk = (
        f"  - key: c\n    work: [i1]\n{STANDING}    pull_requests: [{{repo: r, branch: feat, state: open}}]\n"
        "    bounces: [{cause: conflict, at: -1h}]\n"
    )
    created = NOW - 2 * HOUR
    rows = rows_of(chunk, project_created={"pj": created}, source_links={("pj", "src"): NOW + MINUTE})
    assert table(rows, "chunks")[0]["minted_at"] == created - timedelta(seconds=1)


def test_a_merged_pull_request_with_no_date_lands_as_its_chunk_leaves_the_land_visit_else_as_it_enters() -> None:
    done = (
        "  - key: c\n    work: [i1]\n    status: done\n    runner: box\n"
        "    history: [{node: build, at: -4h}, {node: signoff, at: -3h}, {node: deliver, at: -2h}]\n"
        "    pull_requests: [{repo: r, branch: feat, state: merged}]\n"
    )
    [left] = table(rows_of(done), "delivery_repo_landed")
    assert left["landed_at"] == NOW - 2 * HOUR + timedelta(seconds=1)
    standing = (
        f"  - key: c\n    work: [i1]\n    repositories: [r, w]\n{STANDING}"
        "    history: [{node: build, at: -4h}, {node: signoff, at: -3h}]\n    pull_requests:\n"
        "      - {repo: r, branch: feat, state: merged}\n      - {repo: w, branch: feat, state: open}\n"
    )
    [entered] = table(rows_of(standing), "delivery_repo_landed")
    assert entered["landed_at"] == NOW - 3 * HOUR + timedelta(seconds=1)


def test_a_poll_timeout_bounce_shares_the_epoch_of_the_land_visit_its_failure_choice_left() -> None:
    chunk = (
        f"  - key: c\n    work: [i1]\n{STANDING}    history:\n"
        "      - {node: build, at: -6h}\n      - {node: signoff, at: -5h}\n"
        "      - {node: deliver, at: -4h, choice: failure}\n      - {node: build, at: -3h}\n"
        "      - {node: signoff, at: -2h}\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n"
        "    bounces: [{cause: poll-timeout, at: -210m}]\n"
    )
    rows = rows_of(chunk)
    bounces, _, _ = epochs(rows)
    left = [row["epoch"] for row in table(rows, "transitions") if row["choice_name"] == "failure"]
    assert [epoch for epoch, _ in bounces] == left


def test_a_bounce_after_the_standing_land_visit_began_moves_its_entry_and_the_transition_into_it() -> None:
    chunk = (
        f"  - key: c\n    work: [i1]\n{STANDING}    history: [{{node: build, at: -3h}}, {{node: signoff, at: -2h}}]\n"
        "    pull_requests: [{repo: r, branch: feat, state: open}]\n    bounces: [{cause: conflict, at: -1h}]\n"
    )
    rows = rows_of(chunk)
    [into] = [row for row in table(rows, "transitions") if row["choice_name"] == "approve"]
    [route] = table(rows, "route_created")
    assert into["recorded_at"] == route["created_at"] == NOW - HOUR


def test_a_bounce_dated_after_the_status_facts_of_the_visit_it_would_move_is_refused_at_its_line() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: paused\n    node: build\n    runner: box\n"
        "    paused: {at: -2h, by: dana}\n    bounces:\n      - {cause: conflict, at: -1h}\n"
    )
    refused_at(chunk, "cause: conflict", "the facts of the chunk's visit at node build")


def test_a_bounce_names_the_pull_requests_not_landed_by_then_and_a_done_chunk_skips_no_closure() -> None:
    chunk = (
        "  - key: c\n    work: [i1]\n    status: done\n    runner: box\n"
        "    history:\n      - {node: build, at: -6h}\n      - {node: signoff, at: -5h}\n"
        "      - {node: deliver, at: -4h, choice: conflict}\n      - {node: build, at: -3h}\n"
        "      - {node: signoff, at: -2h}\n      - {node: deliver, at: -1h}\n"
        "    pull_requests: [{repo: r, branch: feat, state: merged, at: -230m}]\n"
        "    bounces: [{cause: conflict, at: -220m}, {cause: conflict, at: -235m}]\n"
    )
    rows = rows_of(chunk)
    unlanded = [len(json.loads(str(row["envelope"]))["unlanded"]) for row in table(rows, "chunk_bounces")]
    assert unlanded == [1, 0]
    assert [row["outcome"] for row in table(rows, "work_item_closures")] == ["closed"]
