"""Durable forge metadata and seed identity bindings."""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel

from blizzard_mock.forge.domain.models import Comment, Issue, Label, PullRequest
from blizzard_mock.forge.internal.sqlite.database import Database

T = TypeVar("T", bound=BaseModel)


class SQLiteForgeState:
    def __init__(self, db: Database) -> None:
        self.db = db

    def begin(self) -> _Transaction:
        return _Transaction(self)

    def reset(self) -> None:
        for family in ("issue", "pull", "label", "seed_number", "seed_git", "number", "comment_id"):
            self.db.delete(family)

    def _get(self, family: str, repo: str, key: str | int, model: type[T]) -> T | None:
        value = self.db.get(family, repo, key)
        return model.model_validate_json(value) if value is not None else None

    def _list(self, family: str, repo: str, model: type[T]) -> list[T]:
        return [model.model_validate_json(row[2]) for row in self.db.rows(family, repo)]

    def get_issue(self, repo: str, number: int) -> Issue | None:
        return self._get("issue", repo, number, Issue)

    def list_issues(self, repo: str, state: str | None, labels: list[str] | None = None) -> list[Issue]:
        return sorted(
            (
                i
                for i in self._list("issue", repo, Issue)
                if (state in (None, "all") or i.state.value == state) and (not labels or set(labels) <= set(i.labels))
            ),
            key=lambda i: i.number,
        )

    def get_pull(self, repo: str, number: int) -> PullRequest | None:
        return self._get("pull", repo, number, PullRequest)

    def list_pulls(self, repo: str, state: str | None) -> list[PullRequest]:
        return sorted(
            (p for p in self._list("pull", repo, PullRequest) if state in (None, "all") or p.state.value == state),
            key=lambda p: p.number,
        )

    def get_label(self, repo: str, name: str) -> Label | None:
        return self._get("label", repo, name, Label)

    def list_labels(self, repo: str) -> list[Label]:
        return sorted(self._list("label", repo, Label), key=lambda x: x.name)

    def get_seed_number(self, repo: str, key: str) -> int | None:
        value = self.db.get("seed_number", repo, key)
        return int(value) if value is not None else None

    def get_seed_git(self, repo: str, key: str) -> tuple[str, str] | None:
        value = self.db.get("seed_git", repo, key)
        return (str(json.loads(value)[0]), str(json.loads(value)[1])) if value is not None else None

    def _next(self, family: str, repo: str) -> int:
        with self.db.transaction():
            value = int(self.db.get(family, repo, "next") or 1)
            self.db.put(family, repo, "next", str(value + 1))
            return value

    def next_number(self, repo: str) -> int:
        return self._next("number", repo)

    def next_comment_id(self, repo: str) -> int:
        return self._next("comment_id", repo)

    def put_issue(self, repo: str, issue: Issue) -> None:
        self.db.put("issue", repo, issue.number, issue.model_dump_json())

    def put_pull(self, repo: str, pull: PullRequest) -> None:
        self.db.put("pull", repo, pull.number, pull.model_dump_json())

    def put_label(self, repo: str, label: Label) -> None:
        self.db.put("label", repo, label.name, label.model_dump_json())

    def put_seed_number(self, repo: str, key: str, number: int) -> None:
        self.db.put("seed_number", repo, key, str(number))

    def put_seed_git(self, repo: str, key: str, head: str, base: str) -> None:
        self.db.put("seed_git", repo, key, json.dumps([head, base]))

    def add_issue_comment(self, repo: str, number: int, comment: Comment) -> None:
        with self.db.transaction():
            issue = self.get_issue(repo, number)
            assert issue is not None
            issue.comments.append(comment)
            self.put_issue(repo, issue)

    def add_pull_comment(self, repo: str, number: int, comment: Comment) -> None:
        with self.db.transaction():
            pull = self.get_pull(repo, number)
            assert pull is not None
            pull.comments.append(comment)
            self.put_pull(repo, pull)


class _Transaction:
    def __init__(self, store: SQLiteForgeState) -> None:
        self.state = store

    def publish(self) -> None:
        pass

    def rollback(self) -> None:
        pass
