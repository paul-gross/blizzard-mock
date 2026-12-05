"""Seed reconciliation decisions without a forge or git backend."""

from datetime import UTC, datetime

from blizzard_mock.forge.domain.git import BranchHistoryCommit
from blizzard_mock.forge.domain.models import Comment, Issue, PullRequest, State
from blizzard_mock.forge.domain.seed import (
    CommentSeed,
    IssueSeed,
    PullSeed,
    SeedCommit,
    issue_differences,
    pull_differences,
)

AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_issue_reconciliation_thread_and_optional_reason() -> None:
    seed = IssueSeed(op="issue", key="i", repo="o/r", title="T", body="B", labels=[], author="a", at=AT, state="open")
    comments = [CommentSeed(op="comment", issue_key="i", author="a", at=AT, body="one")]
    issue = Issue(number=1, title="T", body="B", user="a", created_at=AT, updated_at=AT, state_reason="completed")
    issue.comments = [Comment(id=1, body="one", user="a", created_at=AT, updated_at=AT)]
    assert issue_differences(seed, comments, issue) == {}
    issue.comments[0].body = "changed"
    assert issue_differences(seed.model_copy(update={"state_reason": None}), comments, issue) == {
        "comments": 1,
        "state_reason": "completed",
    }
    issue.state = State.CLOSED
    assert issue_differences(seed, comments, issue)["state"] == "closed"


def test_pull_reconciliation_history_state_and_optional_checks() -> None:
    commit = SeedCommit(message="m", author="a", at=AT, files={"same": "x", "new": "y"})
    seed = PullSeed(
        op="pull",
        key="p",
        repo="o/r",
        branch="feature",
        base="main",
        title="T",
        body="B",
        author="a",
        at=AT,
        state="open",
        commits=[commit],
    )
    pull = PullRequest(
        number=2, title="T", body="B", user="a", head="feature", base="main", created_at=AT, updated_at=AT
    )
    history = [BranchHistoryCommit("m", "a", {"new": "y"})]
    assert pull_differences(seed, pull, history, {"same": "x"}, checks_pending=True) == {}
    pull.merged = True
    changed = seed.model_copy(update={"checks": "passed"})
    assert pull_differences(changed, pull, history, {"same": "x"}, checks_pending=True) == {
        "state": "merged",
        "checks": "pending",
    }
    history[0] = BranchHistoryCommit("m", "a", {"new": None})
    assert "commits" in pull_differences(seed, pull, history, {"same": "x"}, checks_pending=False)
