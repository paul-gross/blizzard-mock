"""SQLite ownership and atomic, reentrant metadata transactions."""

import os
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock


class Database:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        path = directory / "forge.db"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            created = False
        else:
            os.close(fd)
            created = True
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        try:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            tables = self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if created and version == 0 and not tables:
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    self.conn.execute(
                        "CREATE TABLE records (family TEXT NOT NULL, repo TEXT NOT NULL, key TEXT NOT NULL, "
                        "value TEXT NOT NULL, PRIMARY KEY(family, repo, key))"
                    )
                    self.conn.execute("PRAGMA application_id=1113212498")
                    self.conn.execute("PRAGMA user_version=1")
                    self.conn.execute("COMMIT")
                except BaseException:
                    self.conn.execute("ROLLBACK")
                    raise
            elif (
                version != 1
                or ("records",) not in tables
                or self.conn.execute("PRAGMA application_id").fetchone()[0] != 1113212498
            ):
                raise ValueError("unsupported forge database format")
            if self.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("corrupt forge database")
            columns = self.conn.execute("PRAGMA table_info(records)").fetchall()
            if [(row[1], row[2], row[3], row[5]) for row in columns] != [
                ("family", "TEXT", 1, 1),
                ("repo", "TEXT", 1, 2),
                ("key", "TEXT", 1, 3),
                ("value", "TEXT", 1, 0),
            ]:
                raise ValueError("unsupported forge database schema")
        except BaseException:
            self.conn.close()
            raise
        self.depth = 0

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        with self.lock:
            outer = self.depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self.depth += 1
            try:
                yield self.conn
                if outer:
                    self.conn.execute("COMMIT")
            except BaseException:
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            finally:
                self.depth -= 1

    def get(self, family: str, repo: str, key: str | int) -> str | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT value FROM records WHERE family=? AND repo=? AND key=?", (family, repo, str(key))
            ).fetchone()
            return str(row[0]) if row else None

    def put(self, family: str, repo: str, key: str | int, value: str) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT INTO records VALUES (?,?,?,?) "
                "ON CONFLICT(family, repo, key) DO UPDATE SET value=excluded.value",
                (family, repo, str(key), value),
            )

    def delete(self, family: str, repo: str | None = None, key: str | int | None = None) -> None:
        with self.transaction():
            if repo is None:
                self.conn.execute("DELETE FROM records WHERE family=?", (family,))
            elif key is None:
                self.conn.execute("DELETE FROM records WHERE family=? AND repo=?", (family, repo))
            else:
                self.conn.execute("DELETE FROM records WHERE family=? AND repo=? AND key=?", (family, repo, str(key)))

    def rows(self, family: str, repo: str | None = None) -> list[tuple[str, str, str]]:
        with self.lock:
            if repo is None:
                rows = self.conn.execute(
                    "SELECT repo,key,value FROM records WHERE family=? ORDER BY rowid", (family,)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT repo,key,value FROM records WHERE family=? AND repo=? ORDER BY rowid", (family, repo)
                ).fetchall()
            return [(str(row[0]), str(row[1]), str(row[2])) for row in rows]

    def close(self) -> None:
        with self.lock:
            self.conn.close()
