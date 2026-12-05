"""SQLite-backed commit-attached check runs."""

import json

from blizzard_mock.forge.domain.models import CheckRun
from blizzard_mock.forge.internal.sqlite.database import Database


class SQLiteCheckRunStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    def runs(self, repo: str, sha: str) -> list[CheckRun] | None:
        value = self._database.get("checks", repo, sha)
        return None if value is None else [CheckRun.model_validate(item) for item in json.loads(value)]

    def replace_all(self, repo: str, sha: str, runs: list[CheckRun]) -> None:
        unique = {run.name: run for run in runs}
        self._database.put("checks", repo, sha, json.dumps([run.model_dump() for run in unique.values()]))

    def put(self, repo: str, sha: str, run: CheckRun) -> None:
        with self._database.transaction():
            runs = {item.name: item for item in self.runs(repo, sha) or []}
            runs[run.name] = run
            self.replace_all(repo, sha, list(runs.values()))

    def clear_all(self) -> None:
        self._database.delete("checks")
