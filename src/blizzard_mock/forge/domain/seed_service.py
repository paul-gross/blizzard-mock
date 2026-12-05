"""Orchestrate fixture seeding through the forge's injected seams."""

from blizzard_mock.forge.domain.apps import IAppRegistry
from blizzard_mock.forge.domain.checks import ICheckRunStore
from blizzard_mock.forge.domain.errors import RepoNotFound, ValidationError
from blizzard_mock.forge.domain.git import ISeedGitBackend
from blizzard_mock.forge.domain.levers import ILeverStore, Lever, LeverKind
from blizzard_mock.forge.domain.models import Comment, Issue, Label, MergeMethod, State
from blizzard_mock.forge.domain.seed import (
    CommentSeed,
    IssueSeed,
    LabelSeed,
    RepositoryDecision,
    RepositorySeed,
    SeedItem,
    differences,
    normalized_commits,
    repository_decision,
)
from blizzard_mock.forge.domain.service import ForgeService
from blizzard_mock.forge.domain.state import ResetForgeState
from blizzard_mock.forge.domain.statuses import IWriteStatusStore
from blizzard_mock.forge.domain.transactions import ForgeTransactionUnit


class SeedService:
    def __init__(
        self,
        git: ISeedGitBackend,
        transactions: ForgeTransactionUnit,
        forge: ForgeService,
        state: ResetForgeState,
        apps: IAppRegistry,
        levers: ILeverStore,
        checks: ICheckRunStore,
        statuses: IWriteStatusStore,
    ) -> None:
        self._git = git
        self._transactions = transactions
        self._forge = forge
        self._state = state
        self._apps = apps
        self._levers = levers
        self._checks = checks
        self._statuses = statuses

    def reset(self) -> None:
        self._state.reset()
        self._apps.clear()
        self._levers.clear_all()
        self._checks.clear_all()
        self._statuses.reset()
        self._git.invalidate_cache()

    def repository(self, seed: RepositorySeed, *, check: bool) -> RepositoryDecision:
        try:
            repo = self._git.get_repo(seed.owner, seed.name)
        except RepoNotFound:
            if not check:
                self._git.create_history(seed.owner, seed.name, seed.default_branch, seed.history)
            return repository_decision(exists=False)
        return repository_decision(
            exists=True, matches=self._git.history_matches(repo, seed.default_branch, seed.history)
        )

    def batch(self, items: list[SeedItem], *, check: bool) -> list[dict[str, object]]:
        repos = [tuple(item.repo.split("/")) for item in items if not isinstance(item, CommentSeed)]
        if any(len(parts) != 2 for parts in repos):
            raise ValidationError("repository must be owner/name")
        comments: dict[str, list[CommentSeed]] = {}
        issue_repos: dict[str, set[str]] = {}
        for item in items:
            if isinstance(item, IssueSeed):
                issue_repos.setdefault(item.key, set()).add(item.repo)
        issues = set(issue_repos)
        for item in items:
            if isinstance(item, CommentSeed):
                if item.issue_key not in issues:
                    raise ValidationError("comment must accompany its issue")
                if len(issue_repos[item.issue_key]) != 1:
                    raise ValidationError("comment issue key is ambiguous across repositories")
                comments.setdefault(item.issue_key, []).append(item)
        results: list[dict[str, object]] = []
        with self._transactions.transaction([(parts[0], parts[1]) for parts in repos], check=check) as tx:
            tx.dirty = False
            for item in items:
                if isinstance(item, CommentSeed):
                    continue
                owner, name = item.repo.split("/")
                repo = tx.git.get_repo(owner, name)
                if isinstance(item, LabelSeed):
                    key = f"{item.repo}/{item.name}"
                    held_label = tx.state.get_label(item.repo, item.name)
                    result: dict[str, object] = {"key": key, "created": held_label is None}
                    if held_label is None:
                        tx.dirty = True
                        tx.state.put_label(item.repo, Label(name=item.name, color=item.color))
                    else:
                        diff = (
                            differences({"color": item.color}, {"color": held_label.color})
                            if "color" in item.model_fields_set
                            else {}
                        )
                        if diff:
                            result["differs"] = diff
                    results.append(result)
                    continue
                number = tx.state.get_seed_number(item.repo, item.key)
                result = {"key": item.key, "created": number is None}
                if number is None:
                    tx.dirty = True
                    if isinstance(item, IssueSeed):
                        number = tx.state.next_number(item.repo)
                        issue = Issue(
                            number=number,
                            title=item.title,
                            body=item.body,
                            labels=item.labels,
                            user=item.author,
                            state=State(item.state),
                            state_reason=item.state_reason,
                            created_at=item.at,
                            updated_at=item.at,
                        )
                        tx.state.put_issue(item.repo, issue)
                        for comment in comments.get(item.key, []):
                            tx.state.add_issue_comment(
                                item.repo,
                                number,
                                Comment(
                                    id=tx.state.next_comment_id(item.repo),
                                    body=comment.body,
                                    user=comment.author,
                                    created_at=comment.at,
                                    updated_at=comment.at,
                                ),
                            )
                    else:
                        if tx.git.branch_exists(repo, item.branch):
                            raise ValidationError("branch already exists")
                        base_sha = tx.git.resolve_ref(repo, item.base)
                        head = tx.git.write_history(repo, item.branch, item.base, [c.history() for c in item.commits])
                        lifecycle = self._forge.for_transaction(tx)
                        view = lifecycle.create_pull(
                            owner,
                            name,
                            title=item.title,
                            body=item.body,
                            head=item.branch,
                            base=item.base,
                            user=item.author,
                        )
                        number = view.pull.number
                        if item.state == "closed":
                            lifecycle.set_pull_state(owner, name, number, state=State.CLOSED)
                        elif item.state == "merged":
                            lifecycle.merge_pull(
                                owner, name, number, method=MergeMethod.MERGE, message=None, sha=None, user=item.author
                            )
                        pull = tx.state.get_pull(item.repo, number)
                        assert pull is not None
                        pull.created_at = item.at
                        tx.state.put_seed_git(item.repo, item.key, head, base_sha)
                        if item.checks == "pending":
                            tx.levers.arm(Lever(kind=LeverKind.CHECKS_PENDING, repo=item.repo, number=number))
                        if not check:
                            result["head_sha"] = head
                    tx.state.put_seed_number(item.repo, item.key, number)
                    if not check:
                        result["number"] = number
                else:
                    result["number"] = number
                    if isinstance(item, IssueSeed):
                        issue = tx.state.get_issue(item.repo, number)
                        if issue is None:
                            raise ValidationError("seed key belongs to another kind")
                        expected: dict[str, object] = {
                            "title": item.title,
                            "body": item.body,
                            "labels": item.labels,
                            "author": item.author,
                            "state": item.state,
                            "state_reason": item.state_reason,
                            "comments": [(c.author, c.body) for c in comments.get(item.key, [])],
                        }
                        held: dict[str, object] = {
                            "title": issue.title,
                            "body": issue.body,
                            "labels": issue.labels,
                            "author": issue.user,
                            "state": issue.state.value,
                            "state_reason": issue.state_reason,
                            "comments": [(c.user, c.body) for c in issue.comments],
                        }
                        if "state_reason" not in item.model_fields_set:
                            expected.pop("state_reason")
                            held.pop("state_reason")
                        diff = differences(expected, held)
                        if "comments" in diff:
                            diff["comments"] = len(issue.comments)
                    else:
                        pull = tx.state.get_pull(item.repo, number)
                        if pull is None:
                            raise ValidationError("seed key belongs to another kind")
                        binding = tx.state.get_seed_git(item.repo, item.key)
                        assert binding is not None
                        result["head_sha"] = binding[0]
                        head = pull.closed_head_sha or (
                            tx.git.resolve_ref(repo, pull.head) if tx.git.branch_exists(repo, pull.head) else binding[0]
                        )
                        actual_commits = tx.git.branch_history(repo, binding[1], head)
                        expected_commits = normalized_commits(item.commits, tx.git.branch_files(repo, binding[1]))
                        held_commits = [(c.message, c.author, dict(c.files)) for c in actual_commits]
                        expected = {
                            "branch": item.branch,
                            "base": item.base,
                            "title": item.title,
                            "body": item.body,
                            "author": item.author,
                            "state": item.state,
                            "commits": expected_commits,
                            "checks": item.checks,
                        }
                        held = {
                            "branch": pull.head,
                            "base": pull.base,
                            "title": pull.title,
                            "body": pull.body,
                            "author": pull.user,
                            "state": "merged" if pull.merged else pull.state.value,
                            "commits": held_commits,
                            "checks": "pending"
                            if tx.levers.find(LeverKind.CHECKS_PENDING, item.repo, number)
                            else "passed",
                        }
                        if "checks" not in item.model_fields_set:
                            expected.pop("checks")
                            held.pop("checks")
                        diff = differences(expected, held)
                    if diff:
                        result["differs"] = diff
                results.append(result)
        return results
