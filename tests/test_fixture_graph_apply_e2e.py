"""Graph fixture application through the real isolated hub API."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment
from tests.support.fixture_runs import command, report
from tests.test_fixture_apply_e2e import get
from tests.test_fixture_apply_e2e import target as target

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]


def test_graph_check_apply_and_changed_definition(target: FixtureApplyEnvironment) -> None:
    document = target.scratch / "graph.yaml"
    document.write_text(
        """\
fixture: 1
kind: graphs
name: graph-test
graphs:
  - definition:
      name: fixture-human-gate
      entry: review
      nodes:
        review:
          executor: runner
          judgement:
            by: human
            choices:
              approve: {description: Approved., to: done}
"""
    )
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    runner = Path(target.env["BZ_RUNNER_RUNTIME"])
    before = get(target, "/api/graphs", tenant)
    assert not ledger.exists()
    assert not runner.exists()

    with target.failing_hub("/never") as requests:
        report(command(target, "check", document))
        assert not any(method != "GET" for method, _, _ in requests)
        assert get(target, "/api/graphs", tenant) == before
        assert not ledger.exists()
        assert not runner.exists()

        requests.clear()
        report(command(target, "apply", document))
        assert sum(method == "POST" and path == "/api/graphs" for method, path, _ in requests) == 1
        after = get(target, "/api/graphs", tenant)
        versions = [graph for graph in after if graph["name"] == "fixture-human-gate"]
        assert len(versions) == 1
        assert versions[0]["effective"]
        detail = get(target, f"/api/graphs/{versions[0]['graph_id']}", tenant)
        assert detail["name"] == "fixture-human-gate"
        ledger_before = ledger.read_bytes() if ledger.exists() else None

        requests.clear()
        again = report(command(target, "apply", document))
        assert not any(again["created"].values())
        assert not any(method != "GET" for method, _, _ in requests)
        assert get(target, "/api/graphs", tenant) == after
        assert (ledger.read_bytes() if ledger.exists() else None) == ledger_before

        document.write_text(document.read_text().replace("Approved.", "Ship it."))
        for verb in ("check", "apply"):
            requests.clear()
            difference = report(command(target, verb, document), 3)
            assert any(item["field"] == "definition_yaml" for item in difference["unreconciled"])
            assert not any(method != "GET" for method, _, _ in requests)
            assert get(target, "/api/graphs", tenant) == after
            assert get(target, f"/api/graphs/{versions[0]['graph_id']}", tenant) == detail
            assert (ledger.read_bytes() if ledger.exists() else None) == ledger_before
    assert not runner.exists()
