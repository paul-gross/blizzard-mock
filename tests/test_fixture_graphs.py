"""Graph reconciliation and actual HTTP boundary counts."""

import json
from pathlib import Path

import httpx2 as httpx
import pytest
import yaml

from blizzard_mock.mock_data.domain.fixture.application import ApplicationRefusal, Document, plan_application
from blizzard_mock.mock_data.domain.fixture.graphs import GraphHandler
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot, read_graphs, write_hub
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture
from tests.support.round_trips import HTTPObserver


def document(text: str) -> Document:
    return Document("graphs.yaml", parse_fixture(text, "graphs.yaml", {}))


class Reader:
    def __init__(self, held: dict[str, str]) -> None:
        self.held = held

    def graphs(self, names: frozenset[str]) -> dict[str, str]:
        return self.held


def test_definition_compares_yaml_data_and_reports_held_text() -> None:
    doc = document("""fixture: 1
kind: graphs
name: test
graphs:
- definition: {name: x, steps: [a, b], nested: {a: 1, b: 2}}
""")
    held = "nested: {b: 2, a: 1}\nsteps: [a, b]\nname: x\n"
    handler = GraphHandler(Reader({"x": held}))
    assert plan_application([doc], {"graphs": handler}).intentions[0].action == "unchanged"
    changed = held.replace("[a, b]", "[b, a]")
    plan = plan_application([doc], {"graphs": GraphHandler(Reader({"x": changed}))})
    assert plan.intentions[0].action == "unreconciled"
    assert (plan.differences[0].field, plan.differences[0].env) == ("definition_yaml", changed)


def test_packaged_is_reference_only_and_required() -> None:
    doc = document("fixture: 1\nkind: graphs\nname: test\npackaged: [garden]\n")
    assert not plan_application([doc], {"graphs": GraphHandler(Reader({"garden": "name: garden"}))}, "p-").intentions
    with pytest.raises(ApplicationRefusal, match="unresolved graph reference garden"):
        plan_application([doc], {"graphs": GraphHandler(Reader({}))})


def test_graph_http_counts_and_noop(tmp_path: Path) -> None:
    fixture = tmp_path / "graphs.yaml"
    fixture.write_text("""fixture: 1
kind: graphs
name: test
packaged: [packaged]
graphs:
- definition: {name: a, nodes: [one]}
- definition: {name: b, nodes: [two]}
""")
    definitions: dict[str, str] = {"packaged": "name: packaged", "unrelated": "name: unrelated"}

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-blizzard-tenant"] == "tenant"
        if request.method == "POST":
            body = json.loads(request.content)
            definition = body["definition_yaml"]
            definitions[yaml.safe_load(definition)["name"]] = definition
            return httpx.Response(201, json={})
        if request.url.path == "/api/graphs":
            return httpx.Response(
                200,
                json=[{"name": name, "graph_id": name, "effective": True} for name in definitions]
                + [{"name": "retired", "graph_id": "old", "effective": False}],
            )
        return httpx.Response(200, json={"definition_yaml": definitions[request.url.path.rsplit("/", 1)[-1]]})

    observer = HTTPObserver(httpx.MockTransport(handle))
    env = FixtureEnvironment({}, "http://localhost:1234", "http://localhost:1235", tmp_path, tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    def ids(*_args: object) -> dict[tuple[str, str], str]:
        return {}

    def forge(*_args: object) -> app.Forge:
        raise AssertionError("forge is not needed")

    ports = app.Collaborators(
        resolve,
        lambda url: [TenantRecord("tenant", "")],
        lambda url: [],
        hub,
        ids,
        lambda url, name: "tenant",
        lambda base, tenant, path, body: write_hub(base, tenant, path, body, transport=observer),
        app.read_ledger,
        app.migrate_ledger,
        app.acknowledge,
        forge,
        read_graphs=lambda base, tenant, names: read_graphs(base, tenant, names, transport=observer),
    )
    reads = app.ReadCollaborators(
        ports.resolve_environment,
        ports.read_identity,
        ports.list_tenants,
        ports.read_hub,
        ports.read_hub_ids,
        ports.read_ledger,
        ports.forge,
        read_graphs=ports.read_graphs,
    )
    app.check_fixtures([fixture], "test", tmp_path, collaborators=reads)
    assert observer.requests == [("GET", "/api/graphs")]
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=ports)
    assert observer.requests.count(("POST", "/api/graphs")) == 2
    observer.requests.clear()
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=ports)
    assert observer.requests == [("GET", "/api/graphs"), ("GET", "/api/graphs/a"), ("GET", "/api/graphs/b")]
    fixture.write_text(fixture.read_text().replace("[one]", "[changed]"))
    plan = app.apply_fixtures([fixture], "test", tmp_path, collaborators=ports)
    assert [difference.field for difference in plan.differences] == ["definition_yaml"]
    assert observer.requests.count(("POST", "/api/graphs")) == 0
    assert not (tmp_path / "fixture-ledger.db").exists()
