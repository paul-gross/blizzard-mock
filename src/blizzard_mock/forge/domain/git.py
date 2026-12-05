"""Read/write git backend Protocols over bare repos.

Mergeability uses real refs; merges update the base branch
(``bzh:repository-split`` / ``bzh:dependency-inversion``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from blizzard_mock.forge.domain.models import Repo


@dataclass(frozen=True)
class GitAuthor:
    name: str
    email: str
    date: str  # ISO-8601, as git records it


@dataclass(frozen=True)
class HistoryCommit:
    """A commit's file updates; unchanged entries are ignored when comparing.

    Author is a fixture key, stored as the git author name with a fixed email.
    Files are UTF-8 whole contents; omitted paths retain their previous contents.
    """

    message: str
    author: str
    at: str
    files: Mapping[str, str]


@dataclass(frozen=True)
class BranchHistoryCommit:
    message: str
    author: str
    files: Mapping[str, str | None]


@dataclass(frozen=True)
class GitCommit:
    sha: str
    message: str
    author: GitAuthor
    parents: list[str] = field(default_factory=list[str])
    tree: str = ""


@dataclass(frozen=True)
class GitTreeEntry:
    path: str
    mode: str
    type: str
    sha: str
    size: int | None


@dataclass(frozen=True)
class GitCompareCommit:
    sha: str
    parents: list[str] = field(default_factory=list[str])


@dataclass(frozen=True)
class GitCompareFile:
    filename: str
    status: str  # GitHub's vocabulary: added/removed/modified/renamed/copied/changed
    sha: str  # blob sha at head; at the merge base for a removed file
    patch: str | None  # None for a binary change
    previous_filename: str | None = None
    additions: int = 0  # the patch's added lines; 0 for a binary change
    deletions: int = 0  # the patch's removed lines; 0 for a binary change


@dataclass(frozen=True)
class GitCompare:
    status: str  # identical/ahead/behind/diverged
    ahead_by: int
    behind_by: int
    merge_base_sha: str
    commits: list[GitCompareCommit]
    files: list[GitCompareFile]  # diff of merge base against head


class IReadGitBackend(Protocol):
    def get_repo(self, owner: str, name: str) -> Repo:
        """Resolve ``owner/name`` to a backing bare repo, reading its default
        branch from ``HEAD``. Raises ``RepoNotFound`` when none backs it."""
        ...

    def branch_exists(self, repo: Repo, branch: str) -> bool: ...

    def resolve_ref(self, repo: Repo, ref: str) -> str:
        """Resolve a branch/ref/sha to its full commit sha. Raises
        ``BranchNotFound`` when it does not resolve."""
        ...

    def get_commit(self, repo: Repo, ref: str) -> GitCommit: ...

    def tree(self, repo: Repo, sha: str, *, recursive: bool) -> list[GitTreeEntry]: ...

    def blob(self, repo: Repo, sha: str) -> bytes: ...

    def compare(self, repo: Repo, base: str, head: str) -> GitCompare:
        """Compare ``base...head``. Raises ``BranchNotFound`` when either side
        does not resolve."""
        ...

    def is_mergeable(self, repo: Repo, base: str, head: str) -> bool:
        """True when ``head`` merges into ``base`` with no conflict, computed
        against real refs (``git merge-tree``)."""
        ...

    def is_ancestor(self, repo: Repo, ancestor: str, descendant: str) -> bool:
        """True when ``ancestor`` is reachable from ``descendant`` — used to
        assert a landed commit is reachable from the base branch."""
        ...

    def carries_merge_commits(self, repo: Repo, base: str, head: str) -> bool:
        """True when ``base..head`` holds a merge commit — a head GitHub will not
        rebase-merge (``rebaseable: false``)."""
        ...


class IWriteGitBackend(IReadGitBackend, Protocol):
    def create(self, owner: str, name: str, files: Mapping[str, str]) -> Repo:
        """Create the bare repo ``owner/name`` with one commit of ``files`` on
        ``main`` and serve it from the next request. Raises ``RepoAlreadyExists``."""
        ...

    def origin(self, repo: Repo) -> str:
        """The path of the bare repo backing ``repo`` — its clone origin."""
        ...

    def merge(self, repo: Repo, base: str, head: str, message: str) -> str:
        """Really merge ``head`` into ``base`` in the bare repo and return the
        new commit sha on ``base``. Raises ``NotMergeable`` on real conflict."""
        ...

    def rebase(self, repo: Repo, base: str, head: str, message: str) -> str:
        """Force replay of ``head``'s commits onto ``base`` and advance ``base``
        to the resulting tip, leaving ``head`` untouched. Identical commit content
        and metadata can yield the same SHA. Raises ``NotMergeable`` on real conflict."""
        ...

    def rebase_update(self, repo: Repo, base: str, head: str, expected_sha: str) -> str: ...

    def squash(self, repo: Repo, base: str, head: str, message: str) -> str:
        """Land ``head``'s changes on ``base`` as one new commit whose only parent is
        ``base``'s tip, advance ``base`` to it, and return its sha — GitHub's
        squash-merge. Raises ``NotMergeable`` on real conflict."""
        ...

    def create_ref(self, repo: Repo, branch: str, sha: str) -> None:
        """Create ``refs/heads/<branch>`` at ``sha``; the caller has checked it is absent."""
        ...

    def delete_ref(self, repo: Repo, branch: str) -> None:
        """Delete ``refs/heads/<branch>``; the caller has checked it exists."""
        ...

    def update_ref(self, repo: Repo, ref: str, sha: str) -> None:
        """Set ``refs/heads/<ref>`` to point at ``sha`` unconditionally — the
        raw ref write behind the domain's fast-forward check."""
        ...


class ISeedGitBackend(IWriteGitBackend, Protocol):
    def invalidate_cache(self) -> None: ...

    """Git operations needed by fixture seeding and its transactions."""

    def branch_history(self, repo: Repo, base: str, head: str) -> list[BranchHistoryCommit]: ...
    def branch_files(self, repo: Repo, ref: str) -> dict[str, str]: ...

    def history_matches(self, repo: Repo, default_branch: str, history: Sequence[HistoryCommit]) -> bool:
        """Compare ordered messages, author keys and effective file updates, ignoring dates."""
        ...

    def create_history(self, owner: str, name: str, default_branch: str, history: Sequence[HistoryCommit]) -> Repo:
        """Create an origin with the supplied nonempty history and default branch."""
        ...

    def write_history(self, repo: Repo, branch: str, base: str, history: Sequence[HistoryCommit]) -> str:
        """Create a branch at base and append the supplied commits, returning its head."""
        ...


class GitTransaction(Protocol):
    @property
    def git(self) -> ISeedGitBackend: ...

    def publish(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


class GitTransactionFactory(Protocol):
    def begin(self, repos: Sequence[tuple[str, str]]) -> GitTransaction: ...
