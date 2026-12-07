"""GitPython adapter for the bare-repo backing model (``IWriteGitBackend``).

All git usage is confined to this file: resolves ``owner/name`` to a bare
repo, reads refs, computes mergeability with ``git merge-tree``, and performs
a real merge via a throwaway linked worktree.
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path
from typing import cast

from git import Repo
from git.exc import BadName, GitCommandError, InvalidGitRepositoryError, NoSuchPathError

from blizzard_mock.forge.domain.errors import (
    BranchNotFound,
    CompareRefNotFound,
    HeadMismatch,
    RepoAlreadyExists,
    RepoNotFound,
)
from blizzard_mock.forge.domain.git import (
    BranchHistoryCommit,
    GitAuthor,
    GitCommit,
    GitCompare,
    GitCompareCommit,
    GitCompareFile,
    GitTreeEntry,
    HistoryCommit,
)
from blizzard_mock.forge.domain.models import Repo as RepoModel
from blizzard_mock.forge.internal.errors import GitErrorFactory

#: ``git diff --name-status`` letter → GitHub's compare ``files[].status``.
_FILE_STATUS = {
    "A": "added",
    "D": "removed",
    "M": "modified",
    "R": "renamed",
    "C": "copied",
    "T": "changed",
}

#: Committer identity stamped on forge-performed merge commits.
_MERGE_IDENTITY = {
    "GIT_AUTHOR_NAME": "blizzard-mock forge",
    "GIT_AUTHOR_EMAIL": "forge@blizzard-mock.local",
    "GIT_COMMITTER_NAME": "blizzard-mock forge",
    "GIT_COMMITTER_EMAIL": "forge@blizzard-mock.local",
}
_HISTORY_EMAIL = "fixture@blizzard-mock.local"


class _GitTransaction:
    def __init__(
        self,
        backend: GitBackend,
        root: Path,
        errors: GitErrorFactory,
        invalidate: Callable[[], None],
        repos: Sequence[tuple[str, str]],
    ) -> None:
        self._invalidate = invalidate
        self._temp = tempfile.TemporaryDirectory(prefix=".forge-transaction-", dir=root)
        self._root = Path(self._temp.name)
        staged_root = self._root / "staged"
        self.git = GitBackend(staged_root, errors)
        self._paths: list[tuple[Path, Path, Path]] = []
        self._published: list[tuple[Path, Path]] = []
        try:
            for owner, name in dict.fromkeys(repos):
                original = Path(backend.origin(backend.get_repo(owner, name)))
                staged = staged_root / owner / f"{name}.git"
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(original, staged, symlinks=True)
                backup = self._root / "backup" / owner / f"{name}.git"
                self._paths.append((original, staged, backup))
        except BaseException:
            self.close()
            raise

    def publish(self) -> None:
        for original, staged, backup in self._paths:
            backup.parent.mkdir(parents=True, exist_ok=True)
            original.rename(backup)
            self._published.append((original, backup))
            staged.rename(original)
        self._invalidate()

    def rollback(self) -> None:
        for original, backup in reversed(self._published):
            if original.exists():
                shutil.rmtree(original)
            backup.rename(original)
        self._published.clear()
        self._invalidate()

    def close(self) -> None:
        self._temp.cleanup()


class GitBackend:
    """Bare-repo git backend. Implements ``IWriteGitBackend``."""

    def __init__(self, repos_dir: Path, error_factory: GitErrorFactory) -> None:
        self._root = repos_dir
        self._errors = error_factory
        self._cache: dict[str, Repo] = {}

    def begin(self, repos: Sequence[tuple[str, str]]) -> _GitTransaction:
        return _GitTransaction(self, self._root, self._errors, self._cache.clear, repos)

    def invalidate_cache(self) -> None:
        self._cache.clear()

    # -- resolution --------------------------------------------------------

    def _candidates(self, owner: str, name: str) -> list[Path]:
        return [
            self._root / owner / f"{name}.git",
            self._root / owner / name,
            self._root / f"{name}.git",
            self._root / name,
            self._root / f"{owner}__{name}.git",
            self._root / f"{owner}__{name}",
        ]

    def _open(self, owner: str, name: str) -> Repo:
        full = f"{owner}/{name}"
        cached = self._cache.get(full)
        if cached is not None:
            return cached
        for path in self._candidates(owner, name):
            if not path.exists():
                continue
            try:
                repo = Repo(path)
            except (InvalidGitRepositoryError, NoSuchPathError):
                continue
            self._cache[full] = repo
            return repo
        raise RepoNotFound(f"no bare repo backs {full} under {self._root}")

    def get_repo(self, owner: str, name: str) -> RepoModel:
        repo = self._open(owner, name)
        return RepoModel(owner=owner, name=name, default_branch=self._default_branch(repo))

    def _default_branch(self, repo: Repo) -> str:
        try:
            ref = repo.git.symbolic_ref("HEAD")
        except GitCommandError:
            return "main"
        return ref.removeprefix("refs/heads/")

    # -- reads -------------------------------------------------------------

    def history_matches(self, repo: RepoModel, default_branch: str, history: Sequence[HistoryCommit]) -> bool:
        git = self._open(repo.owner, repo.name)
        if self._default_branch(git) != default_branch:
            return False
        try:
            commits = list(reversed(list(git.iter_commits(f"refs/heads/{default_branch}", first_parent=True))))
        except (BadName, GitCommandError):
            return False
        # A pull request merged after the declared history leaves only merge commits on the first-parent line.
        declared, merged = commits[: len(history)], commits[len(history) :]
        if len(declared) != len(history) or any(len(held.parents) < 2 for held in merged):
            return False
        files: dict[str, bytes] = {}
        for held, expected in zip(declared, history, strict=True):
            if len(held.parents) > 1 or held.message != expected.message:
                return False
            if held.author.name != expected.author or held.author.email != _HISTORY_EMAIL:
                return False
            files.update({path: content.encode("utf-8") for path, content in expected.files.items()})
            actual = {
                entry.path: self.blob(repo, entry.sha)
                for entry in self.tree(repo, held.tree.hexsha, recursive=True)
                if entry.type == "blob"
            }
            if actual != files:
                return False
        return True

    def branch_files(self, repo: RepoModel, ref: str) -> dict[str, str]:
        sha = self.resolve_ref(repo, ref)
        return {
            entry.path: self.blob(repo, entry.sha).decode("utf-8", errors="surrogateescape")
            for entry in self.tree(repo, sha, recursive=True)
            if entry.type == "blob"
        }

    def branch_history(self, repo: RepoModel, base: str, head: str) -> list[BranchHistoryCommit]:
        git = self._open(repo.owner, repo.name)
        try:
            merge_base = git.git.merge_base(base, head).strip()
            commits = list(reversed(list(git.iter_commits(f"{merge_base}..{head}", first_parent=True))))
            result: list[BranchHistoryCommit] = []
            for commit in commits:
                parent = commit.parents[0]
                files: dict[str, str | None] = {}
                for diff in parent.diff(commit):
                    if diff.b_blob is not None and diff.b_path is not None:
                        files[diff.b_path] = cast(bytes, diff.b_blob.data_stream.read()).decode(
                            "utf-8", errors="surrogateescape"
                        )
                    elif diff.a_path is not None:
                        files[diff.a_path] = None
                result.append(BranchHistoryCommit(str(commit.message), commit.author.name or "", files))
            return result
        except (BadName, GitCommandError) as exc:
            raise BranchNotFound("branch history not found") from exc

    def branch_exists(self, repo: RepoModel, branch: str) -> bool:
        git = self._open(repo.owner, repo.name)
        try:
            git.git.rev_parse("--verify", "--quiet", f"refs/heads/{branch}")
        except GitCommandError:
            return False
        return True

    def resolve_ref(self, repo: RepoModel, ref: str) -> str:
        git = self._open(repo.owner, repo.name)
        for candidate in (f"refs/heads/{ref}", ref):
            try:
                return git.git.rev_parse("--verify", f"{candidate}^{{commit}}")
            except GitCommandError:
                continue
        raise BranchNotFound(f"ref does not resolve in {repo.full_name}: {ref}")

    def get_commit(self, repo: RepoModel, ref: str) -> GitCommit:
        git = self._open(repo.owner, repo.name)
        sha = self.resolve_ref(repo, ref)
        commit = git.commit(sha)
        author = GitAuthor(
            name=str(commit.author.name),
            email=str(commit.author.email),
            date=commit.authored_datetime.isoformat(),
        )
        return GitCommit(
            sha=commit.hexsha,
            message=str(commit.message),
            author=author,
            parents=[p.hexsha for p in commit.parents],
            tree=commit.tree.hexsha,
        )

    def tree(self, repo: RepoModel, sha: str, *, recursive: bool) -> list[GitTreeEntry]:
        git = self._open(repo.owner, repo.name)
        try:
            args = ["-r", "-t", "-l"] if recursive else ["-l"]
            text = git.git.ls_tree(*args, "-z", sha)
            result: list[GitTreeEntry] = []
            for line in text.split("\0"):
                if not line:
                    continue
                metadata, path = line.split("\t", 1)
                mode, kind, oid, size = metadata.split()
                result.append(
                    GitTreeEntry(path=path, mode=mode, type=kind, sha=oid, size=None if size == "-" else int(size))
                )
            return result
        except (BadName, ValueError, GitCommandError) as exc:
            raise CompareRefNotFound(f"tree not found: {sha}") from exc

    def blob(self, repo: RepoModel, sha: str) -> bytes:
        git = self._open(repo.owner, repo.name)
        try:
            obj = git.rev_parse(sha)
            if obj.type != "blob":
                raise ValueError("not a blob")
            return cast(bytes, obj.data_stream.read())
        except (BadName, ValueError, GitCommandError) as exc:
            raise CompareRefNotFound(f"blob not found: {sha}") from exc

    def compare(self, repo: RepoModel, base: str, head: str) -> GitCompare:
        git = self._open(repo.owner, repo.name)
        base_sha = self.resolve_ref(repo, base)
        head_sha = self.resolve_ref(repo, head)
        merge_base = git.git.merge_base(base_sha, head_sha)
        ahead_by = int(git.git.rev_list("--count", f"{base_sha}..{head_sha}"))
        behind_by = int(git.git.rev_list("--count", f"{head_sha}..{base_sha}"))
        if ahead_by and behind_by:
            status = "diverged"
        elif ahead_by:
            status = "ahead"
        elif behind_by:
            status = "behind"
        else:
            status = "identical"
        commits: list[GitCompareCommit] = []
        for line in git.git.rev_list("--reverse", "--topo-order", "--parents", f"{base_sha}..{head_sha}").splitlines():
            sha, *parents = cast("list[str]", line.split())
            commits.append(GitCompareCommit(sha=sha, parents=parents))
        return GitCompare(
            status=status,
            ahead_by=ahead_by,
            behind_by=behind_by,
            merge_base_sha=merge_base,
            commits=commits,
            files=self._diff_files(git, merge_base, head_sha),
        )

    def _diff_files(self, git: Repo, base_sha: str, head_sha: str) -> list[GitCompareFile]:
        fields = git.git.diff("--name-status", "-M", "-z", base_sha, head_sha).split("\0")
        files: list[GitCompareFile] = []
        i = 0
        while i < len(fields) and fields[i]:
            letter = fields[i][0]
            if letter in "RC":
                previous, filename = fields[i + 1], fields[i + 2]
                i += 3
            else:
                previous, filename = None, fields[i + 1]
                i += 2
            paths = [p for p in (previous, filename) if p is not None]
            raw = git.git.diff("-M", base_sha, head_sha, "--", *paths)
            hunk_start = raw.find("\n@@")
            patch = raw[hunk_start + 1 :] if hunk_start != -1 else None
            body: list[str] = patch.split("\n") if patch is not None else []
            blob_at = base_sha if letter == "D" else head_sha
            files.append(
                GitCompareFile(
                    filename=filename,
                    status=_FILE_STATUS[letter],
                    sha=git.git.rev_parse(f"{blob_at}:{filename}"),
                    patch=patch,
                    previous_filename=previous if letter == "R" else None,
                    additions=sum(1 for line in body if line.startswith("+")),
                    deletions=sum(1 for line in body if line.startswith("-")),
                )
            )
        return files

    def is_mergeable(self, repo: RepoModel, base: str, head: str) -> bool:
        git = self._open(repo.owner, repo.name)
        base_sha = self.resolve_ref(repo, base)
        head_sha = self.resolve_ref(repo, head)
        try:
            git.git.merge_tree("--write-tree", base_sha, head_sha)
        except GitCommandError:
            return False
        return True

    def is_ancestor(self, repo: RepoModel, ancestor: str, descendant: str) -> bool:
        git = self._open(repo.owner, repo.name)
        anc = self.resolve_ref(repo, ancestor)
        desc = self.resolve_ref(repo, descendant)
        try:
            git.git.merge_base("--is-ancestor", anc, desc)
        except GitCommandError:
            return False
        return True

    def carries_merge_commits(self, repo: RepoModel, base: str, head: str) -> bool:
        git = self._open(repo.owner, repo.name)
        span = f"{self.resolve_ref(repo, base)}..{self.resolve_ref(repo, head)}"
        return int(git.git.rev_list("--merges", "--count", span)) > 0

    def origin(self, repo: RepoModel) -> str:
        return str(Path(self._open(repo.owner, repo.name).git_dir))

    # -- writes ------------------------------------------------------------

    def create_history(self, owner: str, name: str, default_branch: str, history: Sequence[HistoryCommit]) -> RepoModel:
        if any(path.exists() for path in self._candidates(owner, name)):
            raise RepoAlreadyExists("repository exists")
        bare_path = self._root / owner / f"{name}.git"
        bare_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            bare_path.mkdir()
        except FileExistsError as exc:
            raise RepoAlreadyExists("repository exists") from exc
        try:
            bare = Repo.init(bare_path, bare=True, initial_branch=default_branch)
            with tempfile.TemporaryDirectory(prefix="forge-history-") as directory:
                work = Repo.init(directory, initial_branch=default_branch)
                self._append_commits(work, Path(directory), history)
                work.git.push(str(bare_path), f"HEAD:refs/heads/{default_branch}")
        except GitCommandError as exc:
            shutil.rmtree(bare_path, ignore_errors=True)
            raise self._errors.from_git(
                exc, "could not create fixture repository", repo=f"{owner}/{name}", op="seed"
            ) from exc
        except BaseException:
            shutil.rmtree(bare_path, ignore_errors=True)
            raise
        self._cache[f"{owner}/{name}"] = bare
        return RepoModel(owner=owner, name=name, default_branch=default_branch)

    def write_history(self, repo: RepoModel, branch: str, base: str, history: Sequence[HistoryCommit]) -> str:
        origin = self.origin(repo)
        base_sha = self.resolve_ref(repo, base)
        with tempfile.TemporaryDirectory(prefix="forge-history-") as directory:
            work = Repo.clone_from(origin, directory, no_checkout=True)
            work.git.checkout("--detach", base_sha)
            self._append_commits(work, Path(directory), history)
            sha = work.head.commit.hexsha
            work.git.push(origin, f"HEAD:refs/heads/{branch}")
        return sha

    def _append_commits(self, work: Repo, root: Path, history: Sequence[HistoryCommit]) -> None:
        for commit in history:
            for relative, content in commit.files.items():
                target = root / relative
                if ".git" in Path(relative).parts or not target.resolve().is_relative_to(root.resolve()):
                    raise ValueError(f"invalid history path: {relative}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            identity = {
                "GIT_AUTHOR_NAME": commit.author,
                "GIT_AUTHOR_EMAIL": _HISTORY_EMAIL,
                "GIT_AUTHOR_DATE": commit.at,
                "GIT_COMMITTER_NAME": commit.author,
                "GIT_COMMITTER_EMAIL": _HISTORY_EMAIL,
                "GIT_COMMITTER_DATE": commit.at,
            }
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as message:
                message.write(commit.message)
                message.flush()
                with work.git.custom_environment(**identity):
                    if commit.files:
                        work.git.add("-f", "--", *(f":(literal){path}" for path in commit.files))
                    work.git.commit("--allow-empty", "--cleanup=verbatim", "-F", message.name)

    def create(self, owner: str, name: str, files: Mapping[str, str]) -> RepoModel:
        if any(path.exists() for path in self._candidates(owner, name)):
            raise RepoAlreadyExists("repository exists")
        bare_path = self._root / owner / f"{name}.git"
        bare_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic claim of the path, so two creates of one name cannot both proceed.
        try:
            bare_path.mkdir()
        except FileExistsError as exc:
            raise RepoAlreadyExists("repository exists") from exc
        tmp = Path(tempfile.mkdtemp(prefix="forge-seed-"))
        try:
            bare = Repo.init(bare_path, bare=True, initial_branch="main")
            # An unborn branch has no ref for a linked worktree to check out, so the seed
            # commit is made in a throwaway repo and pushed into the bare one.
            work = Repo.init(tmp, initial_branch="main")
            for relative, content in files.items():
                target = tmp / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            with work.git.custom_environment(**_MERGE_IDENTITY):
                work.git.add("-f", "--", *(f":(literal){path}" for path in files))
                work.git.commit("-m", "chore: seed repository")
                work.git.push(str(bare_path), "main:refs/heads/main")
        except BaseException:
            # A half-made repo would answer 409 to every retry and serve a repo with no main.
            shutil.rmtree(bare_path, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self._cache[f"{owner}/{name}"] = bare
        return RepoModel(owner=owner, name=name, default_branch="main")

    def merge(self, repo: RepoModel, base: str, head: str, message: str) -> str:
        head_sha = self.resolve_ref(repo, head)
        # Attached to `base`, so the merge commit advances that branch ref directly —
        # no explicit update_ref needed, unlike rebase's detached worktree below.
        with (
            self._throwaway_worktree(repo, checkout_ref=base, detach=False) as work,
            work.git.custom_environment(**_MERGE_IDENTITY),
        ):
            try:
                work.git.merge("--no-ff", "-m", message, head_sha)
            except GitCommandError as exc:
                self._raise_op_error(
                    exc, work, repo, base, head, op="merge", conflict_markers=("CONFLICT", "Automatic merge failed")
                )
            return work.git.rev_parse("HEAD")

    def rebase(self, repo: RepoModel, base: str, head: str, message: str) -> str:
        git = self._open(repo.owner, repo.name)
        head_sha = self.resolve_ref(repo, head)
        # Detached, not on the head branch, so replaying its commits never rewrites the
        # head ref itself — only base is advanced explicitly below.
        with (
            self._throwaway_worktree(repo, checkout_ref=head_sha, detach=True) as work,
            work.git.custom_environment(**_MERGE_IDENTITY),
        ):
            try:
                work.git.rebase("--force-rebase", base)
            except GitCommandError as exc:
                self._raise_op_error(
                    exc, work, repo, base, head, op="rebase", conflict_markers=("CONFLICT", "could not apply")
                )
            new_sha = work.git.rev_parse("HEAD")
        git.git.update_ref(f"refs/heads/{base}", new_sha)
        return new_sha

    def rebase_update(self, repo: RepoModel, base: str, head: str, expected_sha: str) -> str:
        git = self._open(repo.owner, repo.name)
        base_sha = self.resolve_ref(repo, base)
        with (
            self._throwaway_worktree(repo, checkout_ref=expected_sha, detach=True) as work,
            work.git.custom_environment(
                GIT_COMMITTER_NAME=_MERGE_IDENTITY["GIT_COMMITTER_NAME"],
                GIT_COMMITTER_EMAIL=_MERGE_IDENTITY["GIT_COMMITTER_EMAIL"],
            ),
        ):
            try:
                work.git.rebase(base_sha)
            except GitCommandError as exc:
                self._raise_op_error(
                    exc, work, repo, base, head, op="rebase", conflict_markers=("CONFLICT", "could not apply")
                )
            new_sha = work.git.rev_parse("HEAD")
        try:
            git.git.update_ref(f"refs/heads/{head}", new_sha, expected_sha)
        except GitCommandError as exc:
            raise HeadMismatch("Head branch was modified. Review and try the update again.") from exc
        return new_sha

    def squash(self, repo: RepoModel, base: str, head: str, message: str) -> str:
        head_sha = self.resolve_ref(repo, head)
        # Attached to `base`, so the squash commit advances that branch ref directly.
        with (
            self._throwaway_worktree(repo, checkout_ref=base, detach=False) as work,
            work.git.custom_environment(**_MERGE_IDENTITY),
        ):
            try:
                work.git.merge("--squash", head_sha)
                work.git.commit("--allow-empty", "-m", message)
            except GitCommandError as exc:
                self._raise_op_error(
                    exc, work, repo, base, head, op="merge", conflict_markers=("CONFLICT", "Automatic merge failed")
                )
            return work.git.rev_parse("HEAD")

    def create_ref(self, repo: RepoModel, branch: str, sha: str) -> None:
        git = self._open(repo.owner, repo.name)
        git.git.update_ref(f"refs/heads/{branch}", sha, "")

    def delete_ref(self, repo: RepoModel, branch: str) -> None:
        git = self._open(repo.owner, repo.name)
        git.git.update_ref("-d", f"refs/heads/{branch}")

    def update_ref(self, repo: RepoModel, ref: str, sha: str) -> None:
        git = self._open(repo.owner, repo.name)
        git.git.update_ref(f"refs/heads/{ref}", sha)

    @contextlib.contextmanager
    def _throwaway_worktree(self, repo: RepoModel, *, checkout_ref: str, detach: bool) -> Generator[Repo]:
        """A throwaway linked worktree at ``checkout_ref``, torn down on the way out
        whether the block raises or not — the seam :meth:`merge` and :meth:`rebase` share
        for their only real difference: attached to a branch (merge) or detached at a sha
        (rebase, so replay never touches the head branch's own ref)."""
        git = self._open(repo.owner, repo.name)
        tmp = Path(tempfile.mkdtemp(prefix="forge-worktree-"))
        try:
            flag = "--detach" if detach else "--checkout"
            git.git.worktree("add", "--force", flag, str(tmp), checkout_ref)
            yield Repo(tmp)
        finally:
            with contextlib.suppress(GitCommandError):
                git.git.worktree("remove", "--force", str(tmp))
            shutil.rmtree(tmp, ignore_errors=True)

    def _raise_op_error(
        self,
        exc: GitCommandError,
        work: Repo,
        repo: RepoModel,
        base: str,
        head: str,
        *,
        op: str,
        conflict_markers: tuple[str, ...],
    ) -> None:
        """Abort ``op`` in ``work`` and raise the errors factory's conflict/generic split —
        the classification :meth:`merge` and :meth:`rebase` share, keyed only by ``op``'s
        own abort subcommand and which text marks a real conflict."""
        text = f"{exc.stdout}\n{exc.stderr}\n{exc}"
        with contextlib.suppress(GitCommandError):
            getattr(work.git, op)("--abort")
        preposition = "into" if op == "merge" else "onto"
        if any(marker in text for marker in conflict_markers):
            raise self._errors.conflict(
                f"{op} of {head} {preposition} {base} conflicts", repo=repo.full_name, op=op
            ) from exc
        raise self._errors.from_git(
            exc, f"{op} of {head} {preposition} {base} failed", repo=repo.full_name, op=op
        ) from exc
