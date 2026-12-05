"""Durable scoped state levers."""

from __future__ import annotations

from blizzard_mock.forge.domain.levers import Lever, LeverKind
from blizzard_mock.forge.internal.sqlite.database import Database


class SQLiteLeverStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def begin(self) -> _Transaction:
        return _Transaction(self)

    def arm(self, lever: Lever) -> None:
        self.db.put("lever", str(lever.kind), lever.scope_key(), lever.model_dump_json())

    def active(self) -> list[Lever]:
        return [Lever.model_validate_json(row[2]) for row in self.db.rows("lever")]

    def find(self, kind: LeverKind, repo: str | None, number: int | None) -> Lever | None:
        return next((lever for lever in self.active() if lever.kind == kind and lever.matches(repo, number)), None)

    def clear(
        self,
        kind: LeverKind,
        repo: str | None,
        number: int | None,
        branch: str | None = None,
        pattern: str | None = None,
    ) -> None:
        scope = Lever(kind=kind, repo=repo, number=number, branch=branch, pattern=pattern).scope_key()
        with self.db.transaction():
            for _, key, _ in self.db.rows("lever", str(kind)):
                if key == scope or key.startswith(scope + "!"):
                    self.db.delete("lever", str(kind), key)

    def clear_all(self) -> None:
        self.db.delete("lever")

    def consume(self, lever: Lever) -> None:
        with self.db.transaction():
            value = self.db.get("lever", str(lever.kind), lever.scope_key())
            if value is None:
                return
            current = Lever.model_validate_json(value)
            if current.remaining is None:
                return
            current.remaining -= 1
            if current.remaining <= 0:
                self.db.delete("lever", str(current.kind), current.scope_key())
            else:
                self.arm(current)


class _Transaction:
    def __init__(self, store: SQLiteLeverStore) -> None:
        self.levers = store

    def publish(self) -> None:
        pass

    def rollback(self) -> None:
        pass
