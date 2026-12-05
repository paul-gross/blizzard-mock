"""Composition checks use only fenced read ports and parse the whole input."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


def _env(tmp_path: Path) -> FixtureEnvironment:
    return FixtureEnvironment({}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path)


def test_all_files_parsed_before_hub_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.yaml").write_text("fixture: 1\nkind: shell\nname: test\n")
    (tmp_path / "b.yaml").write_text("not: [valid")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def no_read(*_args: object) -> HubSnapshot:
        pytest.fail("hub contacted before parsing")

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", no_read)
    with pytest.raises(ValueError, match=r"b.yaml"):
        app.check_fixtures([tmp_path], "test", tmp_path)
    assert not (tmp_path / "fixtures").exists()


def test_existing_unsafe_forge_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "shell.yaml"
    path.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = FixtureEnvironment({"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "", tmp_path, tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def read(*_args: object) -> HubSnapshot:
        return HubSnapshot("t", {"forges": [{"api_base": "http://example.com"}]}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", read)
    with pytest.raises(ValueError, match="forge endpoint"):
        app.check_fixtures([path], "test", tmp_path)
    assert not (tmp_path / "fixtures").exists()


def test_prefixed_plan_reads_ledger_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = _env(tmp_path)
    count: list[int] = []

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def ledger(*_args: object) -> dict[tuple[str, str, str], app.LedgerEntry]:
        count.append(1)
        return {}

    class Forge:
        def lookup(self, owner: str, name: str) -> None:
            return None

    def forge(*_args: object) -> Forge:
        return Forge()

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_ledger", ledger)
    monkeypatch.setattr(app, "FixtureForge", forge)
    app.check_fixtures([fixture], "work", tmp_path, "p-")
    assert count == [1]


def test_check_accepts_read_only_ports_without_constructing_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\n")

    class ReadOnlyForge:
        def lookup(self, owner: str, name: str) -> None:
            return None

    reads = app.ReadCollaborators(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url: HubSnapshot("tenant", {"version": 3}, [], {}),
        lambda _url, _tenant, _kinds: {},
        lambda _runtime: {},
        lambda _environment, _url: ReadOnlyForge(),
    )

    def no_writers() -> app.Collaborators:
        pytest.fail("check constructed write collaborators")

    monkeypatch.setattr(app, "_collaborators", no_writers)
    app.check_fixtures([fixture], "work", tmp_path, "p-", collaborators=reads)
    monkeypatch.setattr(app, "_read_collaborators", lambda: reads)
    app.check_fixtures([fixture], "work", tmp_path, "p-")


def test_stale_ids_adopt_authoritative_record_and_missing_record_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text(
        "fixture: 1\nkind: shell\nname: test\nprojects: [{slug: held, name: Held}, {slug: vanished, name: Vanished}]\n"
    )
    app.acknowledge(tmp_path, "project", "held", "old", minted_id="old-id")
    app.acknowledge(tmp_path, "project", "vanished", "old", minted_id="missing-id")
    env = _env(tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3, "projects": [{"slug": "held", "name": "Held"}]}, [], {})

    def ids(*_args: object) -> dict[tuple[str, str], str]:
        return {("project", "held"): "new-id"}

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_hub_ids", ids)
    before = (tmp_path / "fixtures" / "ledger.db").read_bytes()
    plan = app.check_fixtures([fixture], "work", tmp_path)
    assert [(i.key, i.action) for i in plan.intentions] == [("held", "adopt"), ("vanished", "create")]
    assert (tmp_path / "fixtures" / "ledger.db").read_bytes() == before


def test_project_resolves_builtin_hub_from_environment_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P, sources: [hub]}]\n")
    env = _env(tmp_path)
    kinds_seen: list[set[str]] = []

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def ids(_url: str, tenant: str, kinds: set[str]) -> dict[tuple[str, str], str]:
        assert tenant == "first"
        kinds_seen.append(kinds)
        return {("source", "hub"): "hub"}

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_hub_ids", ids)
    result = app.check_fixtures([fixture], "work", tmp_path)
    assert kinds_seen == [{"project", "source"}]
    assert result.intentions[0].value["sources"] == ["hub"]
    assert not (tmp_path / "fixtures").exists()


def test_apply_with_injected_collaborators(tmp_path: Path) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P}]\n")
    events: list[tuple[str, object]] = []
    written = False

    def ids(_url: str, _tenant: str, _kinds: set[str]) -> dict[tuple[str, str], str]:
        return {("project", "p"): "project-id"} if written else {}

    def write(_url: str, _tenant: str, path: str, body: object) -> None:
        nonlocal written
        events.append((path, body))
        written = True

    def ack(hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str) -> None:
        events.append(("ack", (kind, key, created_at, store, minted_id)))

    ports = app.Collaborators(
        lambda _env, _workspace: _env_fixture,
        lambda _url: HubSnapshot("tenant", {"version": 3}, [], {}),
        ids,
        write,
        lambda _runtime: {},
        ack,
        app.FixtureForge,
    )
    _env_fixture = _env(tmp_path)
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    plan = app.apply_fixtures([fixture], "work", tmp_path, now=lambda: instant, collaborators=ports)

    assert [(item.key, item.action) for item in plan.intentions] == [("p", "create")]
    assert events == [
        ("/api/config/apply", {"version": 3, "projects": [{"slug": "p", "name": "P"}]}),
        ("ack", ("project", "p", instant.isoformat(), "hub", "project-id")),
    ]
    assert not (tmp_path / "fixtures").exists()
