"""Forge effects remain distinct from hub configuration effects."""

from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, DeclarationView, Document, Intention
from blizzard_mock.mock_data.domain.fixture.shell import ShellHandler
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_forge import ForgeRepository
from blizzard_mock.mock_data.internal.fixture_forge_plan import plan_forge_repositories
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


def _identity(_url: str) -> list[TenantRecord]:
    return [TenantRecord("tenant", "")]


def test_forge_plan_preserves_hub_action() -> None:
    context = {"owner": "org", "repo": "p-repo", "base_branch": "main"}
    hub = Intention("repository", "p-repo", "create", context=context)
    plan, effects = plan_forge_repositories(ApplicationPlan((hub,), ()), lambda _owner, _repo: None, {})
    assert [(item.kind, item.action) for item in plan.intentions] == [
        ("repository", "create"),
        ("forge_repository", "create"),
    ]
    assert effects == ((hub, False, False),)


def test_unreconciled_repository_blocks_even_an_adoption_intention() -> None:
    hub = Intention("repository", "p-repo", "adopt")
    conflict = Intention("repository", "p-repo", "unreconciled")

    def no_lookup(_owner: str, _repo: str) -> ForgeRepository | None:
        pytest.fail("unreconciled repository must not be looked up")

    original = ApplicationPlan((hub, conflict), ())
    plan, effects = plan_forge_repositories(original, no_lookup, {})
    assert plan == original
    assert effects == ()


def test_check_and_apply_report_missing_forge_for_existing_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = tmp_path / "shell.yaml"
    document.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = FixtureEnvironment({}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path)
    context = {"owner": "org", "repo": "p-repo", "base_branch": "main"}
    created: list[tuple[str, str, str]] = []

    class Forge:
        def __init__(self, *_args: object) -> None:
            pass

        def lookup(self, owner: str, repo: str) -> ForgeRepository | None:
            return ForgeRepository(f"{owner}/{repo}", "main") if created else None

        def create(self, owner: str, repo: str, branch: str, **_kwargs: object) -> None:
            created.append((owner, repo, branch))

    def plan(*args: object) -> ApplicationPlan:
        handlers = args[1]
        assert isinstance(handlers, dict)
        cast(ShellHandler, handlers["shell"]).plan(cast(Sequence[Document], args[0]), "", DeclarationView({}))
        return ApplicationPlan((Intention("repository", "p-repo", "unchanged", context=context),), ())

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def read_hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_identity", _identity)
    monkeypatch.setattr(app, "read_hub", read_hub)
    monkeypatch.setattr(app, "plan_application", plan)
    monkeypatch.setattr(app, "FixtureForge", Forge)
    checked = app.check_fixtures([document], "work", tmp_path, "p-")
    assert not created
    applied = app.apply_fixtures([document], "work", tmp_path, "p-")
    assert checked == applied
    assert [(item.kind, item.action) for item in checked.intentions] == [
        ("repository", "unchanged"),
        ("forge_repository", "create"),
    ]
    assert created == [("org", "p-repo", "main")]
