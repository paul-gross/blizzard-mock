"""The codebase kind compares and creates a repository's history through the forge's seed route."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, cast

from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Document, Intention, plan_application
from blizzard_mock.mock_data.domain.fixture.codebase import CodebaseHandler
from blizzard_mock.mock_data.internal.fixture_forge import ForgeRepository
from blizzard_mock.mock_data.internal.fixture_forge_plan import plan_forge_repositories
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture

Outcome = Literal["created", "same", "different"]
INSTANT = datetime(2026, 1, 10, tzinfo=UTC)
CODEBASE = """fixture: 1
kind: codebase
name: toy
repo: {owner: org, name: toy, default_branch: main}
history:
  - {message: first, author: dana, at: -2d, files: {a.txt: one}}
  - {message: second, author: ghost, at: "2026-01-02T00:00:00Z", files: {a.txt: two}}
"""


class Forge:
    def __init__(self, outcome: Outcome) -> None:
        self.outcome: Outcome = outcome
        self.calls: list[tuple[str, str, str, Sequence[Mapping[str, object]], bool]] = []

    def seed_history(
        self, owner: str, name: str, branch: str, history: Sequence[Mapping[str, object]], *, check: bool = False
    ) -> Outcome:
        self.calls.append((owner, name, branch, history, check))
        return self.outcome


def plan(forge: Forge, prefix: str = "") -> ApplicationPlan:
    document = Document("codebase.yaml", parse_fixture(CODEBASE, "codebase.yaml", {}))
    handler = CodebaseHandler(forge, {prefix + "dana": prefix + "dana-user"}, INSTANT)
    return plan_application([document], {"codebase": handler}, prefix)


def test_new_history_is_created_with_people_resolved_and_only_checked() -> None:
    forge = Forge("created")
    result = plan(forge)
    [intention] = result.intentions
    assert (intention.kind, intention.key, intention.action) == ("codebase", "org/toy", "create")
    history = cast(list[dict[str, str]], intention.value["history"])
    assert [commit["author"] for commit in history] == ["dana-user", "ghost"]
    assert history[0]["at"] == "2026-01-08T00:00:00+00:00"
    assert [(call[0], call[1], call[2], call[4]) for call in forge.calls] == [("org", "toy", "main", True)]


def test_held_history_is_unchanged() -> None:
    result = plan(Forge("same"))
    assert [item.action for item in result.intentions] == ["unchanged"]
    assert result.differences == ()


def test_changed_history_is_unreconciled_naming_history() -> None:
    result = plan(Forge("different"))
    assert [item.action for item in result.intentions] == ["unreconciled"]
    assert [(d.kind, d.key, d.field) for d in result.differences] == [("codebase", "org/toy", "history")]


def test_prefix_names_the_prefixed_repository() -> None:
    forge = Forge("created")
    plan(forge, "p1-")
    assert forge.calls[0][1] == "p1-toy"


def test_created_codebase_stands_in_for_the_shell_initial_commit() -> None:
    context = {"owner": "org", "repo": "toy", "base_branch": "main"}
    codebase = Intention("codebase", "org/toy", "create", context=context)
    shell = Intention("repository", "toy", "create", context=context)
    _, effects = plan_forge_repositories(ApplicationPlan((codebase, shell), ()), lambda _o, _r: None, {})
    assert effects == ((shell, True, False),)


def test_shell_repository_without_codebase_is_still_created() -> None:
    context = {"owner": "org", "repo": "toy", "base_branch": "main"}
    shell = Intention("repository", "toy", "create", context=context)
    _, effects = plan_forge_repositories(ApplicationPlan((shell,), ()), lambda _o, _r: None, {})
    assert effects == ((shell, False, False),)


def test_held_repository_lookup_still_adopts() -> None:
    context = {"owner": "org", "repo": "toy", "base_branch": "main"}
    shell = Intention("repository", "toy", "create", context=context)
    held = ForgeRepository("org/toy", "main")
    _, effects = plan_forge_repositories(ApplicationPlan((shell,), ()), lambda _o, _r: held, {})
    assert effects == ((shell, True, False),)
