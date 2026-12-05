"""Existing foreign or empty databases are never initialized as forge databases."""

import sqlite3
from pathlib import Path

import pytest

from blizzard_mock.forge.internal.sqlite.database import Database


@pytest.mark.parametrize("foreign_sqlite", [False, True])
def test_existing_empty_database_is_rejected_without_modification(tmp_path: Path, foreign_sqlite: bool) -> None:
    path = tmp_path / "forge.db"
    if foreign_sqlite:
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version=0")
    else:
        path.touch()
    before = path.read_bytes()

    with pytest.raises(ValueError, match="unsupported forge database format"):
        Database(tmp_path)

    assert path.read_bytes() == before


def test_new_database_initializes_and_reopens(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.put("test", "repo", "key", "value")
    database.close()

    reopened = Database(tmp_path)
    assert reopened.get("test", "repo", "key") == "value"
    reopened.close()
