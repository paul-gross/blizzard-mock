"""SQLite-backed commit status histories and read controls."""

import json

from blizzard_mock.forge.domain.statuses import Status, StatusSpec
from blizzard_mock.forge.internal.sqlite.database import Database


class SQLiteStatusStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    def history(self, repo: str, sha: str) -> list[Status]:
        value = self._database.get("statuses", repo, sha)
        return [] if value is None else [Status.model_validate(item) for item in json.loads(value)]

    def replace(self, repo: str, sha: str, statuses: list[StatusSpec]) -> None:
        with self._database.transaction():
            next_id = int(self._database.get("status_counter", "", "next_id") or "1")
            history = [
                Status(**status.model_dump(), id=next_id + len(statuses) - i - 1) for i, status in enumerate(statuses)
            ]
            self._database.put("status_counter", "", "next_id", str(next_id + len(history)))
            self._database.put("statuses", repo, sha, json.dumps([s.model_dump() for s in history]))

    def read_error(self, repo: str, sha: str) -> int | None:
        value = self._database.get("status_errors", repo, sha)
        return None if value is None else int(value)

    def set_read_error(self, repo: str, sha: str, status: int | None) -> None:
        if status is None:
            self._database.delete("status_errors", repo, sha)
        else:
            self._database.put("status_errors", repo, sha, str(status))

    def clear_all(self) -> None:
        with self._database.transaction():
            self._database.delete("statuses")
            self._database.delete("status_errors")

    def reset(self) -> None:
        with self._database.transaction():
            self.clear_all()
            self._database.delete("status_counter")
