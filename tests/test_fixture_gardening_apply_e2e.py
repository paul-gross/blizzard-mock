"""Gardening fixture application through an isolated real hub and forge."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, persistence_failure_driver
from tests.support.fixture_runs import MOCK, command, observed_apply, report
from tests.test_fixture_apply_e2e import export, get
from tests.test_fixture_apply_e2e import target as target

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

GRAPH = """\
fixture: 1
kind: graphs
name: graph
graphs:
  - definition:
      name: garden-routine
      entry: review
      nodes:
        review:
          executor: runner
          judgement:
            by: human
            choices:
              approve: {description: Approved., to: done}
"""

SHELL = """\
fixture: 1
kind: shell
name: shell
projects:
  - {slug: orchard, name: Orchard}
people:
  - {key: alice, username: alice, display_name: Alice, email: alice@example.test, role: contributor}
"""

GARDEN = """\
fixture: 1
kind: gardening
name: garden
scopes:
  - {slug: trees, description: Trees, project: orchard}
routines:
  - {slug: prune, name: Prune, graph_name: garden-routine, default_scope_slug: trees,
     scopes: [trees], project: orchard}
cadences:
  - slug: yearly
    name: Yearly
    schedule: {cron: "0 0 1 1 *", zone: UTC}
    chores:
      - {key: prune, routine: prune, scopes: all, mode: delta}
    project: orchard
proposals:
  - {key: open, routine: prune, class: hygiene, at: "2025-01-01T00:00:00Z",
     title: Open, body: Open body}
  - {key: passed, routine: prune, class: hygiene, at: "2025-01-01T00:00:00Z",
     title: Passed, body: Passed body, closure: {kind: passed, by: alice, at: "2025-01-02T00:00:00Z"}}
  - {key: minted, routine: prune, class: hygiene, at: "2025-01-01T00:00:00Z",
     title: Minted, body: Minted body,
     closure: {kind: accepted, item_outcome: minted, by: alice, at: "2025-01-02T00:00:00Z"}}
  - {key: declined, routine: prune, class: hygiene, at: "2025-01-01T00:00:00Z",
     title: Declined, body: Declined body,
     closure: {kind: accepted, item_outcome: declined, by: alice, at: "2025-01-02T00:00:00Z"}}
"""


def documents(target: FixtureApplyEnvironment, *, graph: bool = True) -> Path:
    directory = target.scratch / "documents"
    directory.mkdir()
    (directory / "shell.yaml").write_text(SHELL)
    (directory / "garden.yaml").write_text(GARDEN)
    if graph:
        (directory / "graph.yaml").write_text(GRAPH)
    return directory


def proposal_rows(target: FixtureApplyEnvironment) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return (
            db.execute("SELECT * FROM garden_proposals ORDER BY proposal_id").fetchall(),
            db.execute("SELECT * FROM garden_proposal_closures ORDER BY proposal_id").fetchall(),
        )


def test_named_tenant_graph_and_garden_are_replanned_after_creation(target: FixtureApplyEnvironment) -> None:
    fixture = target.scratch / "named-documents"
    fixture.mkdir()
    (fixture / "graph.yaml").write_text(
        GRAPH.replace("name: garden-routine", "name: custom-garden") + "packaged: [garden-routine]\n"
    )
    (fixture / "garden.yaml").write_text("""fixture: 1
kind: gardening
name: garden
scopes: [{slug: trees, project: default}]
routines: [{slug: prune, name: Prune, project: default, graph_name: custom-garden, default_scope_slug: trees}]
""")
    tenant_before = get(target, "/api/admin/tenants")
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with target.failing_hub("/never") as requests:
        prospective = report(command(target, "check", fixture, "--tenant", "new-garden"))
        assert prospective["created"]["tenant"] == 1
        assert not any(method != "GET" for method, _, _ in requests)
        assert get(target, "/api/admin/tenants") == tenant_before
        assert not ledger.exists()
        report(command(target, "apply", fixture, "--tenant", "new-garden"))
    tenant = next(item["tenant_id"] for item in get(target, "/api/admin/tenants") if item["name"] == "new-garden")
    graphs = get(target, "/api/graphs", tenant)
    assert any(graph["name"] == "garden-routine" for graph in graphs)
    custom = next(graph for graph in graphs if graph["name"] == "custom-garden" and graph["effective"])
    assert get(target, f"/api/graphs/{custom['graph_id']}", tenant)["name"] == "custom-garden"
    state = export(target, tenant)
    assert any(scope["slug"] == "trees" for scope in state["scopes"])
    assert any(routine["slug"] == "prune" and routine["graph_name"] == "custom-garden" for routine in state["routines"])
    report(command(target, "check", fixture, "--tenant", "new-garden"))
    report(command(target, "apply", fixture, "--tenant", "new-garden"))

    collision_fixture = target.scratch / "collision.yaml"
    collision_fixture.write_text(
        "fixture: 1\nkind: graphs\nname: collision\ngraphs: [{definition: {name: garden-routine}}]\n"
    )
    collision = report(command(target, "check", collision_fixture, "--tenant", "new-garden"), 3)
    assert any(item["field"] == "definition_yaml" for item in collision["unreconciled"])


def test_named_tenant_missing_graph_refuses_only_after_creation(target: FixtureApplyEnvironment) -> None:
    fixture = target.scratch / "garden.yaml"
    fixture.write_text("""fixture: 1
kind: gardening
name: garden
scopes: [{slug: trees, project: default}]
routines: [{slug: prune, project: default, graph_name: not-a-packaged-graph, default_scope_slug: trees}]
""")
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with target.failing_hub("/never") as requests:
        report(command(target, "check", fixture, "--tenant", "new-garden"))
        assert not any(method != "GET" for method, _, _ in requests)
        assert not ledger.exists()
        result = command(target, "apply", fixture, "--tenant", "new-garden")
        assert result.returncode == 4, (result.stdout, result.stderr)
        assert "unresolved graph reference not-a-packaged-graph" in result.stderr
        assert [path for method, path, _ in requests if method != "GET"] == ["/api/admin/tenants"]
    assert ledger.exists()
    assert any(item["name"] == "new-garden" for item in get(target, "/api/admin/tenants"))
    assert command(target, "check", fixture, "--tenant", "new-garden").returncode == 2


def test_named_tenant_packaged_graph_collision_is_replanned(target: FixtureApplyEnvironment) -> None:
    fixture = target.scratch / "collision.yaml"
    fixture.write_text("fixture: 1\nkind: graphs\nname: collision\ngraphs: [{definition: {name: garden-routine}}]\n")
    prospective = report(command(target, "check", fixture, "--tenant", "new-garden"))
    assert prospective["created"]["tenant"] == 1
    assert prospective["created"]["graph"] == 1
    assert not prospective["unreconciled"]

    applied = report(command(target, "apply", fixture, "--tenant", "new-garden"), 3)
    assert any(item["field"] == "definition_yaml" for item in applied["unreconciled"])
    tenant = next(item["tenant_id"] for item in get(target, "/api/admin/tenants") if item["name"] == "new-garden")
    graphs = get(target, "/api/graphs", tenant)
    assert len([graph for graph in graphs if graph["name"] == "garden-routine"]) == 1


def test_same_apply_garden_readback_and_closure_difference(target: FixtureApplyEnvironment) -> None:
    directory = documents(target)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    before = export(target, tenant), get(target, "/api/graphs", tenant), proposal_rows(target)
    with target.failing_hub("/never") as requests:
        report(command(target, "check", directory))
        assert not any(method != "GET" for method, _, _ in requests)
        assert (export(target, tenant), get(target, "/api/graphs", tenant), proposal_rows(target)) == before
        assert not ledger.exists()

        requests.clear()
        writes = target.scratch / "writes.log"
        writes.write_text("")
        report(observed_apply(target, directory, writes))
        assert sum(method == "POST" and path == "/api/graphs" for method, path, _ in requests) == 1
        statements = writes.read_text().lower().splitlines()
        for table in ("garden_proposals", "garden_proposal_closures"):
            assert sum(line.lstrip().startswith(f"insert into {table} ") for line in statements) == 1

        graphs = get(target, "/api/graphs", tenant)
        graph = next(item for item in graphs if item["name"] == "garden-routine" and item["effective"])
        assert get(target, f"/api/graphs/{graph['graph_id']}", tenant)["name"] == "garden-routine"
        state = export(target, tenant)
        for section, slug in (("scopes", "trees"), ("routines", "prune"), ("cadences", "yearly")):
            assert any(item["slug"] == slug for item in state[section])
        member = next(item for item in get(target, "/api/members", tenant) if item["username"] == "alice")
        proposals = get(target, "/api/projects/orchard/garden-proposals", tenant)["proposals"]
        assert {item["title"] for item in proposals} == {"Open", "Passed", "Minted", "Declined"}
        for item in proposals:
            assert get(target, f"/api/garden-proposals/{item['proposal_id']}", tenant) == item
            assert item["origin"] == "routine-run"
            assert item["created_by"] is None
            assert item["routine_name"] == "prune"
            closure = item["closure"]
            if item["title"] == "Open":
                assert closure is None
            else:
                assert closure["closed_by"] == member["user_id"]
                assert closure["closure"] == ("passed" if item["title"] == "Passed" else "accepted")
                assert (
                    closure["item_outcome"]
                    == {"Passed": None, "Minted": "minted", "Declined": "declined"}[item["title"]]
                )

        rows = proposal_rows(target)
        ledger_before = ledger.read_bytes()
        writes.write_text("")
        requests.clear()
        report(observed_apply(target, directory, writes))
        assert not any(method != "GET" for method, _, _ in requests)
        assert writes.read_text() == ""
        assert proposal_rows(target) == rows
        assert ledger.read_bytes() == ledger_before
        (directory / "garden.yaml").write_text(GARDEN.replace("item_outcome: declined", "item_outcome: minted"))
        for verb in ("check", "apply"):
            requests.clear()
            difference = report(command(target, verb, directory), 3)
            assert any(item["field"] == "closure" for item in difference["unreconciled"])
            assert not any(method != "GET" for method, _, _ in requests)
            assert proposal_rows(target) == rows
            assert ledger.read_bytes() == ledger_before

    env = {
        key: value
        for key, value in target.env.items()
        if key
        not in {
            "BZ_RUNNER_DIR",
            "BZ_RUNNER_URL",
            "BZ_RUNNER_RUNTIME",
            "BLIZZARD_RUNNER_URL",
            "BLIZZARD_LEASE_ID",
        }
    }
    result = subprocess.run(
        [
            str(MOCK.parent / "blizzard/.venv/bin/blizzard"),
            "dev",
            "check-invariants",
            "--hub-url",
            target.env["BZ_HUB_URL"],
        ],
        cwd=target.layout.workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_prefixes_share_held_graph(target: FixtureApplyEnvironment) -> None:
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    response = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/graphs/sync",
        headers={"X-Blizzard-Tenant": tenant},
        trust_env=False,
    )
    response.raise_for_status()
    directory = documents(target, graph=False)
    (directory / "graph.yaml").write_text("fixture: 1\nkind: graphs\nname: packaged\npackaged: [garden-routine]\n")
    graphs = get(target, "/api/graphs", tenant)
    assert any(item["name"] == "garden-routine" and item["effective"] for item in graphs)
    for prefix in ("one-", "two-"):
        report(command(target, "apply", directory, "--prefix", prefix))
    assert get(target, "/api/graphs", tenant) == graphs
    state = export(target, tenant)
    for prefix in ("one-", "two-"):
        for section, slug in (("scopes", "trees"), ("routines", "prune"), ("cadences", "yearly")):
            assert any(item["slug"] == prefix + slug for item in state[section])
        routine = next(item for item in state["routines"] if item["slug"] == prefix + "prune")
        assert routine["graph_name"] == "garden-routine"
        proposals = get(target, f"/api/projects/{prefix}orchard/garden-proposals", tenant)["proposals"]
        assert len(proposals) == 4
        assert all(item["routine_name"] == prefix + "prune" for item in proposals)


@pytest.mark.parametrize("boundary", ["after_pending", "after_store_commit"])
def test_proposal_pending_recovery(target: FixtureApplyEnvironment, boundary: str) -> None:
    directory = documents(target)
    # Establish config and actor separately so the injected failure reaches the proposal batch.
    garden = directory / "garden.yaml"
    garden.unlink()
    report(command(target, "apply", directory))
    garden.write_text(GARDEN)
    failed = subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            persistence_failure_driver(boundary),
            "fixture",
            "apply",
            str(directory),
            "--env",
            "work",
            "--report",
            "json",
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert failed.returncode == 4, (failed.stdout, failed.stderr)
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with sqlite3.connect(ledger) as db:
        reserved = db.execute(
            "SELECT kind, key, minted_id, state FROM fixture_keys WHERE kind = 'proposal' ORDER BY key"
        ).fetchall()
    assert len(reserved) == 4
    assert all(row[2] and row[3] == "pending" for row in reserved)
    failed_rows, ledger_before = proposal_rows(target), ledger.read_bytes()
    report(command(target, "check", directory))
    assert proposal_rows(target) == failed_rows
    assert ledger.read_bytes() == ledger_before
    report(command(target, "apply", directory))
    with sqlite3.connect(ledger) as db:
        done = db.execute(
            "SELECT kind, key, minted_id, state FROM fixture_keys WHERE kind = 'proposal' ORDER BY key"
        ).fetchall()
    assert done == [(kind, key, minted_id, "done") for kind, key, minted_id, _ in reserved]
    rows, ledger_before = proposal_rows(target), ledger.read_bytes()
    assert len(rows[0]) == 4 and len(rows[1]) == 3
    report(command(target, "apply", directory))
    assert proposal_rows(target) == rows
    assert ledger.read_bytes() == ledger_before


def test_prefixed_slug_retry_and_rerun(target: FixtureApplyEnvironment) -> None:
    directory = documents(target)
    garden = directory / "garden.yaml"
    garden.unlink()
    report(command(target, "apply", directory, "--prefix", "p-"))
    garden.write_text("""fixture: 1
kind: gardening
name: garden
scopes: [{slug: trees, project: orchard}]
routines: [{slug: prune, name: Prune, graph_name: garden-routine, default_scope_slug: trees, project: orchard}]
cadences:
  - slug: yearly
    name: Yearly
    schedule: {cron: "0 0 1 1 *", zone: UTC}
    chores: [{key: prune, routine: prune, scopes: all, mode: delta}]
    project: orchard
""")
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    before = ledger.read_bytes()
    report(command(target, "check", directory, "--prefix", "p-"))
    assert ledger.read_bytes() == before
    with target.failing_hub("/api/config/apply", after_effect=True) as requests:
        failed = command(target, "apply", directory, "--prefix", "p-")
        assert failed.returncode != 0
        assert any(method == "POST" and path == "/api/config/apply" for method, path, _ in requests)
        assert not any(method == "PATCH" for method, _, _ in requests)
    routine = next(r for r in export(target, tenant)["routines"] if r["slug"] == "p-prune")
    assert routine["name"] == "Prune"
    before = ledger.read_bytes()
    report(command(target, "check", directory, "--prefix", "p-"))
    assert ledger.read_bytes() == before
    report(command(target, "apply", directory, "--prefix", "p-"))
    state = export(target, tenant)
    routine = next(r for r in state["routines"] if r["slug"] == "p-prune")
    assert routine["name"] == "Prune"
    assert routine["graph_name"] == "p-garden-routine"
    assert routine["default_scope_slug"] == "p-trees"
    cadence = next(c for c in state["cadences"] if c["slug"] == "p-yearly")
    assert cadence["chores"][0]["routine"] == "p-prune"
    before = ledger.read_bytes()
    with target.failing_hub("/never") as requests:
        report(command(target, "check", directory, "--prefix", "p-"))
        report(command(target, "apply", directory, "--prefix", "p-"))
        assert not any(method != "GET" for method, _, _ in requests)
    assert ledger.read_bytes() == before
