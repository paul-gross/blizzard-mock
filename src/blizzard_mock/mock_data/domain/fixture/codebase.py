"""Codebase fixtures: a repository's commit history, compared with the forge that holds it."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal, Protocol, cast

from .application import ApplicationPlan, ApplicationRefusal, Difference, Document, Intention
from .models import CodebaseFixture
from .time import resolve_invitation_time


class HistoryForge(Protocol):
    def seed_history(
        self, owner: str, name: str, branch: str, history: Sequence[Mapping[str, object]], *, check: bool = False
    ) -> Literal["created", "same", "different"]: ...


class CodebaseHandler:
    def __init__(self, forge: HistoryForge, people: Mapping[str, str], instant: datetime) -> None:
        self._forge = forge
        self._people = people
        self._instant = instant

    def validate(self, documents: Sequence[Document]) -> None:
        seen: set[str] = set()
        for document in documents:
            fixture = cast(CodebaseFixture, document.fixture)
            key = f"{fixture.repo.owner}/{fixture.repo.name}"
            if key in seen:
                raise ApplicationRefusal(f"{document.location(('repo',))}: duplicate codebase {key}")
            seen.add(key)
            if not fixture.history:
                raise ApplicationRefusal(f"{document.location(('history',))}: codebase {key} has no commits")

    def plan(self, documents: Sequence[Document], prefix: str, declarations: object = None) -> ApplicationPlan:
        intentions: list[Intention] = []
        differences: list[Difference] = []
        for document in documents:
            fixture = cast(CodebaseFixture, document.fixture)
            repo = fixture.repo
            key = f"{repo.owner}/{repo.name}"
            history = [
                {
                    "message": commit.message,
                    "author": self._people.get(commit.author, commit.author),
                    "at": resolve_invitation_time(commit.at, self._instant).isoformat(),
                    "files": dict(commit.files),
                }
                for commit in fixture.history
            ]
            outcome = self._forge.seed_history(repo.owner, repo.name, repo.default_branch, history, check=True)
            action = {"created": "create", "same": "unchanged", "different": "unreconciled"}[outcome]
            if outcome == "different":
                differences.append(
                    Difference("codebase", key, "history", "a different history", f"{len(history)} commits")
                )
            intentions.append(
                Intention(
                    "codebase",
                    key,
                    action,
                    {"history": history},
                    {"owner": repo.owner, "repo": repo.name, "base_branch": repo.default_branch},
                )
            )
        return ApplicationPlan(tuple(intentions), tuple(differences))
