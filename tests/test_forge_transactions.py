"""Atomic forge batches against real bare repositories."""

import asyncio
import subprocess
from pathlib import Path

import httpx2 as httpx
import pytest
import structlog

from blizzard_mock.forge.app import create_app
from blizzard_mock.forge.config import ForgeConfig
from blizzard_mock.forge.domain.git import HistoryCommit
from blizzard_mock.forge.domain.levers import Lever, LeverKind
from blizzard_mock.forge.domain.models import Comment, MergeMethod
from blizzard_mock.forge.domain.service import ForgeService
from blizzard_mock.forge.domain.transactions import ForgeTransaction, ForgeTransactionUnit
from blizzard_mock.forge.internal.errors import GitErrorFactory
from blizzard_mock.forge.internal.git_backend import GitBackend
from blizzard_mock.forge.internal.lever_store import InMemoryLeverStore


def _history(content: str) -> list[HistoryCommit]:
    return [HistoryCommit(content, "alice", "2026-01-01T12:00:00+00:00", {"file": content})]


def _snapshot(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_transaction_publish_check_and_pull_lifecycle(tmp_path: Path) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    repo = backend.create_history("org", "repo", "main", _history("initial"))
    app = create_app(ForgeConfig(tmp_path))
    unit: ForgeTransactionUnit = app.state.transactions
    service: ForgeService = app.state.service
    original = _snapshot(Path(backend.origin(repo)))
    with unit.transaction([("org", "repo")], check=True) as tx:
        staged_repo = tx.git.get_repo("org", "repo")
        tx.git.write_history(staged_repo, "feature", "main", _history("feature"))
        bound = service.for_transaction(tx)
        pull = bound.create_pull("org", "repo", title="title", body="", head="feature", base="main", user="alice")
        tx.state.put_seed_number("org/repo", "key", pull.pull.number)
        tx.levers.arm(Lever(kind=LeverKind.CHECKS_PENDING, repo="org/repo", number=pull.pull.number))
    assert _snapshot(Path(backend.origin(repo))) == original
    assert not backend.branch_exists(repo, "feature")
    assert service.list_pulls("org", "repo", "all").views == []

    with unit.transaction([("org", "repo")]) as tx:
        staged_repo = tx.git.get_repo("org", "repo")
        tx.git.write_history(staged_repo, "feature", "main", _history("feature"))
        bound = service.for_transaction(tx)
        pull = bound.create_pull("org", "repo", title="title", body="", head="feature", base="main", user="alice")
        number = pull.pull.number
        tx.state.put_seed_number("org/repo", "key", number)
        bound.merge_pull("org", "repo", number, method=MergeMethod.MERGE, message=None, sha=None, user="alice")
    assert backend.branch_exists(repo, "feature")
    assert service.get_pull("org", "repo", number).pull.merged
    with unit.transaction([("org", "repo")], check=True) as tx:
        assert tx.state.get_seed_number("org/repo", "key") == number


def test_publication_failure_restores_all_repositories_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    repos = [backend.create_history("org", name, "main", _history(name)) for name in ("one", "two")]
    bases = [backend.resolve_ref(repo, "main") for repo in repos]
    for repo, base in zip(repos, bases, strict=True):
        backend.create_ref(repo, "existing", base)
    before = [_snapshot(Path(backend.origin(repo))) for repo in repos]
    app = create_app(ForgeConfig(tmp_path))
    unit: ForgeTransactionUnit = app.state.transactions
    service: ForgeService = app.state.service
    issues = [
        service.create_issue("org", repo.name, title=f"existing {repo.name}", body="body", user="alice", labels=[])
        for repo in repos
    ]
    for repo, issue in zip(repos, issues, strict=True):
        service.create_issue_comment("org", repo.name, issue.number, body="held", user="alice")
    levers: InMemoryLeverStore = app.state.levers
    levers.arm(Lever(kind=LeverKind.CHECKS_FAILED, repo="org/one", number=1))
    failed_shas: list[str] = []
    rename = Path.rename
    with unit.transaction([("org", "one")], check=True) as tx:
        held = tx.state.get_issue("org/one", issues[0].number)
        assert held is not None
        held.comments[0].body = "preview"
        tx.state.next_comment_id("org/one")
    assert [comment.body for comment in service.list_issue_comments("org", "one", issues[0].number)] == ["held"]

    def apply(tx: ForgeTransaction) -> list[str]:
        heads: list[str] = []
        bound = service.for_transaction(tx)
        for repo, issue in zip(repos, issues, strict=True):
            head = tx.git.write_history(repo, "feature", "main", _history(f"changed {repo.name}"))
            heads.append(head)
            pull = bound.create_pull(
                "org", repo.name, title=f"pull {repo.name}", body="pull body", head="feature", base="main", user="alice"
            )
            assert pull.pull.number == 2
            tx.state.put_seed_number(repo.full_name, "key", pull.pull.number)
            held = tx.state.get_issue(repo.full_name, issue.number)
            assert held is not None
            comment = held.comments[0]
            tx.state.add_issue_comment(
                repo.full_name,
                issue.number,
                Comment(
                    id=tx.state.next_comment_id(repo.full_name),
                    body="added",
                    user="bob",
                    created_at=comment.created_at,
                    updated_at=comment.updated_at,
                ),
            )
            bound.merge_pull(
                "org", repo.name, pull.pull.number, method=MergeMethod.MERGE, message=None, sha=None, user="alice"
            )
            tx.levers.arm(Lever(kind=LeverKind.CHECKS_PENDING, repo=repo.full_name, number=pull.pull.number))
        return heads

    def fail_second(path: Path, target: str | Path) -> Path:
        if "staged" in path.parts and path.name == "two.git":
            raise OSError("injected publication failure")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_second)
    with pytest.raises(OSError, match="injected"), unit.transaction([("org", "one"), ("org", "two")]) as tx:
        failed_shas.extend(apply(tx))
    for repo, snapshot, sha in zip(repos, before, failed_shas, strict=True):
        assert _snapshot(Path(backend.origin(repo))) == snapshot
        assert not backend.branch_exists(repo, "feature")
        assert subprocess.run(["git", "--git-dir", backend.origin(repo), "cat-file", "-e", sha]).returncode != 0
    for repo, issue in zip(repos, issues, strict=True):
        assert [comment.body for comment in service.list_issue_comments("org", repo.name, issue.number)] == ["held"]
        assert service.list_pulls("org", repo.name, "all").views == []
    with unit.transaction([("org", "one"), ("org", "two")], check=True) as tx:
        for repo in repos:
            assert tx.state.get_seed_number(repo.full_name, "key") is None
            assert tx.state.next_number(repo.full_name) == 2
            assert tx.state.next_comment_id(repo.full_name) == 2
        assert tx.levers.find(LeverKind.CHECKS_FAILED, "org/one", 1) is not None
        assert tx.levers.find(LeverKind.CHECKS_PENDING, "org/one", 2) is None

    monkeypatch.setattr(Path, "rename", rename)
    with unit.transaction([("org", "one"), ("org", "two")]) as tx:
        heads = apply(tx)
    for repo, issue, base, head in zip(repos, issues, bases, heads, strict=True):
        origin = backend.origin(repo)
        assert backend.resolve_ref(repo, "existing") == base
        assert backend.resolve_ref(repo, "feature") == head
        merged = backend.resolve_ref(repo, "main")
        assert merged != base and backend.is_ancestor(repo, base, merged) and backend.is_ancestor(repo, head, merged)
        assert (
            subprocess.check_output(["git", "--git-dir", origin, "show", "main:file"], text=True)
            == f"changed {repo.name}"
        )
        assert subprocess.check_output(["git", "--git-dir", origin, "show", "existing:file"], text=True) == repo.name
        assert subprocess.check_output(
            ["git", "--git-dir", origin, "for-each-ref", "--format=%(refname)", "refs/heads"], text=True
        ).splitlines() == ["refs/heads/existing", "refs/heads/feature", "refs/heads/main"]
        pull = service.get_pull("org", repo.name, 2).pull
        assert pull.merged and pull.merge_commit_sha == merged and pull.title == f"pull {repo.name}"
        assert pull.body == "pull body" and pull.head == "feature" and pull.base == "main"
        held_issue = service.get_issue("org", repo.name, issue.number)
        assert held_issue.title == f"existing {repo.name}" and held_issue.body == "body"
        comments = service.list_issue_comments("org", repo.name, issue.number)
        assert [(comment.id, comment.body, comment.user) for comment in comments] == [
            (1, "held", "alice"),
            (2, "added", "bob"),
        ]
    with unit.transaction([("org", "one"), ("org", "two")], check=True) as tx:
        for repo in repos:
            assert tx.state.get_seed_number(repo.full_name, "key") == 2
            assert tx.state.next_number(repo.full_name) == 3
            assert tx.state.next_comment_id(repo.full_name) == 3
            assert tx.levers.find(LeverKind.CHECKS_PENDING, repo.full_name, 2) is not None
        assert tx.levers.find(LeverKind.CHECKS_FAILED, "org/one", 1) is not None
        assert len(tx.levers.active()) == 3


@pytest.mark.asyncio
async def test_ordinary_request_waits_for_transaction(tmp_path: Path) -> None:
    backend = GitBackend(tmp_path, GitErrorFactory(structlog.get_logger()))
    repo = backend.create_history("org", "repo", "main", _history("initial"))
    base = backend.resolve_ref(repo, "main")
    app = create_app(ForgeConfig(tmp_path))
    unit: ForgeTransactionUnit = app.state.transactions
    staged = asyncio.Event()
    release = asyncio.Event()
    levers: InMemoryLeverStore = app.state.levers
    levers.arm(Lever(kind=LeverKind.RATE_LIMITED, repo="org/repo", remaining=1))

    @app.post("/_seed/test-transaction")
    async def transaction() -> dict[str, bool]:
        with unit.transaction([("org", "repo")]) as tx:
            repo = tx.git.get_repo("org", "repo")
            tx.git.write_history(repo, "feature", "main", _history("feature"))
            staged.set()
            await release.wait()
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://forge") as client:
        writer = asyncio.create_task(client.post("/_seed/test-transaction"))
        await asyncio.wait_for(staged.wait(), 5)
        requests = [
            asyncio.create_task(client.get("/repos/org/repo/commits/feature")),
            asyncio.create_task(
                client.post("/repos/org/repo/issues", json={"title": "ordinary", "body": "", "user": "alice"})
            ),
            asyncio.create_task(client.post("/graphql", json={"query": "{ viewer { login } }"})),
            asyncio.create_task(client.get(f"/org/repo/commit/{base}")),
            asyncio.create_task(client.get("/_levers")),
            asyncio.create_task(client.post("/_levers/checks_pending", json={"repo": "org/repo", "number": 1})),
        ]
        await asyncio.sleep(0.05)
        assert all(not request.done() for request in requests)
        rate = levers.find(LeverKind.RATE_LIMITED, "org/repo", None)
        assert rate is not None and rate.remaining == 1
        release.set()
        assert (await writer).status_code == 200
        responses = await asyncio.gather(*requests)
        assert [response.status_code for response in responses] == [403, 201, 200, 200, 200, 200]
        assert levers.find(LeverKind.RATE_LIMITED, "org/repo", None) is None
        assert (await client.get("/repos/org/repo/commits/feature")).status_code == 200
