"""Decisions for the fixture seed control plane."""

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, field_validator

from blizzard_mock.forge.domain.git import BranchHistoryCommit, HistoryCommit
from blizzard_mock.forge.domain.models import Issue, PullRequest


class RepositoryDecision(IntEnum):
    CREATED = 201
    MATCHES = 200
    DIFFERS = 409


@dataclass(frozen=True)
class RepositorySeed:
    owner: str
    name: str
    default_branch: str
    history: tuple[HistoryCommit, ...]


def repository_decision(*, exists: bool, matches: bool = False) -> RepositoryDecision:
    if not exists:
        return RepositoryDecision.CREATED
    return RepositoryDecision.MATCHES if matches else RepositoryDecision.DIFFERS


def validate_ref(value: str) -> str:
    """Validate a Git branch name without consulting or mutating a repository."""
    if (
        not value
        or value == "@"
        or value.startswith(("-", "/"))
        or value.endswith(("/", "."))
        or ".." in value
        or "@{" in value
        or "//" in value
        or any(ord(c) < 32 or ord(c) == 127 or c in " ~^:?*[\\" for c in value)
        or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
    ):
        raise ValueError("invalid branch")
    return value


class TimedSeed(BaseModel):
    at: AwareDatetime

    @field_validator("at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class SeedCommit(TimedSeed):
    message: str
    author: str
    at: AwareDatetime
    files: dict[str, str]

    def history(self) -> HistoryCommit:
        return HistoryCommit(self.message, self.author, self.at.isoformat(), self.files)


class LabelSeed(BaseModel):
    op: Literal["label"]
    repo: str
    name: str
    color: str | None = None


class IssueSeed(TimedSeed):
    op: Literal["issue"]
    key: str
    repo: str
    title: str
    body: str
    labels: list[str]
    author: str
    at: AwareDatetime
    state: Literal["open", "closed"]
    state_reason: str | None = None


class CommentSeed(TimedSeed):
    op: Literal["comment"]
    issue_key: str
    author: str
    at: AwareDatetime
    body: str


class PullSeed(TimedSeed):
    op: Literal["pull"]
    key: str
    repo: str
    branch: str
    base: str
    title: str
    body: str
    author: str
    at: AwareDatetime
    state: Literal["open", "closed", "merged"]
    commits: list[SeedCommit]
    checks: Literal["pending", "passed"] = "passed"


SeedItem = LabelSeed | IssueSeed | CommentSeed | PullSeed


def differences(expected: dict[str, object], held: dict[str, object]) -> dict[str, object]:
    return {field: value for field, value in held.items() if expected[field] != value}


def normalized_commits(commits: list[SeedCommit], initial: dict[str, str]) -> list[tuple[str, str, dict[str, str]]]:
    files = dict(initial)
    result: list[tuple[str, str, dict[str, str]]] = []
    for commit in commits:
        changes = {path: content for path, content in commit.files.items() if files.get(path) != content}
        files.update(commit.files)
        result.append((commit.message, commit.author, changes))
    return result


def issue_differences(seed: IssueSeed, comments: list[CommentSeed], issue: Issue) -> dict[str, object]:
    expected: dict[str, object] = {
        "title": seed.title,
        "body": seed.body,
        "labels": seed.labels,
        "author": seed.author,
        "state": seed.state,
        "comments": [(c.author, c.body) for c in comments],
    }
    held: dict[str, object] = {
        "title": issue.title,
        "body": issue.body,
        "labels": issue.labels,
        "author": issue.user,
        "state": issue.state.value,
        "comments": [(c.user, c.body) for c in issue.comments],
    }
    if "state_reason" in seed.model_fields_set:
        expected["state_reason"] = seed.state_reason
        held["state_reason"] = issue.state_reason
    diff = differences(expected, held)
    if "comments" in diff:
        diff["comments"] = len(issue.comments)
    return diff


def pull_differences(
    seed: PullSeed,
    pull: PullRequest,
    commits: list[BranchHistoryCommit],
    base_files: dict[str, str],
    *,
    checks_pending: bool,
) -> dict[str, object]:
    expected: dict[str, object] = {
        "branch": seed.branch,
        "base": seed.base,
        "title": seed.title,
        "body": seed.body,
        "author": seed.author,
        "state": seed.state,
        "commits": normalized_commits(seed.commits, base_files),
    }
    held: dict[str, object] = {
        "branch": pull.head,
        "base": pull.base,
        "title": pull.title,
        "body": pull.body,
        "author": pull.user,
        "state": "merged" if pull.merged else pull.state.value,
        "commits": [(c.message, c.author, dict(c.files)) for c in commits],
    }
    if "checks" in seed.model_fields_set:
        expected["checks"] = seed.checks
        held["checks"] = "pending" if checks_pending else "passed"
    diff = differences(expected, held)
    if "commits" in diff:
        diff["commits"] = [
            (c.message, c.author, {path: _json_file_content(content) for path, content in c.files.items()})
            for c in commits
        ]
    return diff


def _json_file_content(content: str | None) -> str | dict[str, str] | None:
    if content is None:
        return None
    try:
        content.encode("utf-8")
    except UnicodeEncodeError:
        raw = content.encode("utf-8", errors="surrogateescape")
        return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii")}
    return content
