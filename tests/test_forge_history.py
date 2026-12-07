"""History operations against real bare origins."""

import subprocess
from dataclasses import replace
from pathlib import Path

import structlog

from blizzard_mock.forge.domain.git import HistoryCommit
from blizzard_mock.forge.internal.errors import GitErrorFactory
from blizzard_mock.forge.internal.git_backend import GitBackend


def test_history_creation_comparison_and_branch(tmp_path: Path) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    history = [
        HistoryCommit("first\n", "alice", "2026-01-01T12:00:00+00:00", {"a": "one"}),
        HistoryCommit("second\n", "bob", "2026-01-02T12:00:00+00:00", {"dir/b": "two", "a": "new"}),
    ]
    repo = backend.create_history("org", "repo", "develop", history)
    origin = backend.origin(repo)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "--git-dir", origin, *args], text=True).strip()

    assert git("symbolic-ref", "HEAD") == "refs/heads/develop"
    assert git("log", "--reverse", "--format=%s|%an|%aI", "develop").splitlines() == [
        "first|alice|2026-01-01T12:00:00Z",
        "second|bob|2026-01-02T12:00:00Z",
    ]
    assert git("show", "develop:dir/b") == "two"
    before = git("count-objects", "-v"), git("show-ref")
    assert backend.history_matches(repo, "develop", [replace(c, at="2020-01-01T00:00:00Z") for c in history])
    for changed in (
        [replace(history[0], message="different\n"), history[1]],
        [replace(history[0], author="other"), history[1]],
        [history[0], replace(history[1], files={"a": "wrong"})],
        history[::-1],
    ):
        assert not backend.history_matches(repo, "develop", changed)
    assert not backend.history_matches(repo, "main", history)
    assert (git("count-objects", "-v"), git("show-ref")) == before
    head = backend.write_history(
        repo,
        "feature/topic",
        "develop",
        [HistoryCommit("feature\n", "carol", "2026-01-03T12:00:00Z", {"a": "feature"})],
    )
    assert git("rev-parse", "feature/topic") == head
    assert git("rev-parse", f"{head}^") == git("rev-parse", "develop")
    assert git("show", f"{head}:a") == "feature"


def test_supplied_ignored_files_are_committed(tmp_path: Path) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    initial = HistoryCommit("initial", "alice", "2026-01-01T12:00:00Z", {".gitignore": "*.log\n", "first.log": "first"})
    repo = backend.create_history("org", "repo", "main", [initial])
    assert backend.history_matches(repo, "main", [initial])
    head = backend.write_history(
        repo, "feature", "main", [HistoryCommit("next", "alice", initial.at, {"second.log": "second"})]
    )
    assert backend.branch_files(repo, head)["second.log"] == "second"

    simple = backend.create("org", "simple", {".gitignore": "*.log\n", "first.log": "first"})
    assert backend.branch_files(simple, "main")["first.log"] == "first"


def test_merges_after_the_declared_history_compare_the_same_and_a_plain_commit_differs(tmp_path: Path) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    initial = HistoryCommit("initial\n", "alice", "2026-01-01T12:00:00Z", {"a": "one"})
    repo = backend.create_history("org", "repo", "main", [initial])
    for branch in ("first", "second"):
        backend.write_history(repo, branch, "main", [HistoryCommit(f"{branch}\n", "bob", initial.at, {branch: "x"})])
        backend.merge(repo, "main", branch, f"Merge {branch}")
    assert backend.history_matches(repo, "main", [initial])
    assert not backend.history_matches(repo, "main", [replace(initial, files={"a": "other"})])

    backend.write_history(repo, "main", "main", [HistoryCommit("extra\n", "alice", initial.at, {"c": "z"})])
    assert not backend.history_matches(repo, "main", [initial])
