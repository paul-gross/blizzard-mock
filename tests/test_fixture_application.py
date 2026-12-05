"""Composition checks use only fenced read ports and parse the whole input."""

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

    def forge(*_args: object) -> object:
        return object()

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_ledger", ledger)
    monkeypatch.setattr(app, "FixtureForge", forge)
    app.check_fixtures([fixture], "work", tmp_path, "p-")
    assert count == [1]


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
