"""Render forge domain objects into vendor-native GitHub REST v3 JSON.

The wire shape lives here, not in the domain (``bzh:domain-core``): URLs,
nested ``user``/``owner`` objects, and ``mergeable_state`` are built against
``base_url`` so a GitHub-shaped client consumes the mock unmodified.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import Any

from blizzard_mock.forge.domain.apps import MockInstallation, MockToken
from blizzard_mock.forge.domain.branch_rules import BranchRuleSpec
from blizzard_mock.forge.domain.git import GitCommit, GitCompare
from blizzard_mock.forge.domain.levers import Lever
from blizzard_mock.forge.domain.models import CheckRun, Comment, Issue, Label, Repo
from blizzard_mock.forge.domain.service import MergeResult, PullView


def _ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(login: str) -> dict[str, Any]:
    return {"login": login, "type": "User"}


def error_json(message: str) -> dict[str, Any]:
    return {"message": message, "documentation_url": "https://docs.github.com/rest"}


def repo_json(repo: Repo, base_url: str, *, private: bool = False) -> dict[str, Any]:
    full = repo.full_name
    return {
        "id": abs(hash(full)) % (10**8),
        "name": repo.name,
        "full_name": full,
        "owner": _user(repo.owner),
        "private": private,
        "default_branch": repo.default_branch,
        "html_url": f"{base_url}/{full}",
        "url": f"{base_url}/repos/{full}",
    }


def issue_json(repo_full: str, issue: Issue, base_url: str, *, is_pull: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "state": issue.state.value,
        "state_reason": issue.state_reason,
        "user": _user(issue.user),
        "labels": issue_labels_json(issue.labels),
        "comments": len(issue.comments),
        "created_at": _ts(issue.created_at),
        "updated_at": _ts(issue.updated_at),
        "html_url": f"{base_url}/{repo_full}/issues/{issue.number}",
        "url": f"{base_url}/repos/{repo_full}/issues/{issue.number}",
        "comments_url": f"{base_url}/repos/{repo_full}/issues/{issue.number}/comments",
    }
    if is_pull:
        payload["pull_request"] = {
            "url": f"{base_url}/repos/{repo_full}/pulls/{issue.number}",
            "html_url": f"{base_url}/{repo_full}/pull/{issue.number}",
        }
    return payload


def issue_labels_json(names: list[str]) -> list[dict[str, Any]]:
    return [{"name": name} for name in names]


def label_json(label: Label) -> dict[str, Any]:
    return {"name": label.name}


def comment_json(repo_full: str, number: int, comment: Comment, base_url: str) -> dict[str, Any]:
    return {
        "id": comment.id,
        "body": comment.body,
        "user": _user(comment.user),
        "created_at": _ts(comment.created_at),
        "updated_at": _ts(comment.updated_at),
        "html_url": f"{base_url}/{repo_full}/issues/{number}#issuecomment-{comment.id}",
        "url": f"{base_url}/repos/{repo_full}/issues/comments/{comment.id}",
    }


def pull_node_id(repo_full: str, number: int) -> str:
    return base64.b64encode(f"PullRequest:{repo_full}#{number}".encode()).decode()


def pull_json(repo_full: str, view: PullView, base_url: str) -> dict[str, Any]:
    pull = view.pull
    return {
        "node_id": pull_node_id(repo_full, pull.number),
        "number": pull.number,
        "title": pull.title,
        "body": pull.body,
        "state": pull.state.value,
        "user": _user(pull.user),
        "created_at": _ts(pull.created_at),
        "updated_at": _ts(pull.updated_at),
        "merged": pull.merged,
        "merged_at": _ts(pull.merged_at) if pull.merged_at else None,
        "merged_by": _user(pull.merged_by) if pull.merged_by else None,
        "merge_commit_sha": pull.merge_commit_sha,
        "mergeable": view.mergeable,
        "mergeable_state": view.mergeable_state.value,
        "rebaseable": view.rebaseable,
        "comments": len(pull.comments),
        "head": {"ref": pull.head, "sha": view.head_sha, "label": pull.head},
        "base": {"ref": pull.base, "sha": view.base_sha, "label": pull.base},
        "html_url": f"{base_url}/{repo_full}/pull/{pull.number}",
        "url": f"{base_url}/repos/{repo_full}/pulls/{pull.number}",
    }


def merge_result_json(result: MergeResult) -> dict[str, Any]:
    return {"sha": result.sha, "merged": result.merged, "message": result.message}


def commit_json(repo_full: str, commit: GitCommit, base_url: str) -> dict[str, Any]:
    return {
        "sha": commit.sha,
        "url": f"{base_url}/repos/{repo_full}/commits/{commit.sha}",
        "html_url": f"{base_url}/{repo_full}/commit/{commit.sha}",
        "commit": {
            "message": commit.message,
            "tree": {"sha": commit.tree},
            "author": {
                "name": commit.author.name,
                "email": commit.author.email,
                "date": commit.author.date,
            },
        },
        "parents": [{"sha": sha} for sha in commit.parents],
    }


def compare_json(repo_full: str, compare: GitCompare, base_url: str) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    for f in compare.files:
        entry: dict[str, Any] = {
            "filename": f.filename,
            "status": f.status,
            "sha": f.sha,
            "additions": f.additions,
            "deletions": f.deletions,
        }
        if f.patch is not None:
            entry["patch"] = f.patch
        if f.previous_filename is not None:
            entry["previous_filename"] = f.previous_filename
        files.append(entry)
    return {
        "status": compare.status,
        "ahead_by": compare.ahead_by,
        "behind_by": compare.behind_by,
        "total_commits": len(compare.commits),
        "merge_base_commit": {
            "sha": compare.merge_base_sha,
            "url": f"{base_url}/repos/{repo_full}/commits/{compare.merge_base_sha}",
        },
        "commits": [
            {
                "sha": c.sha,
                "url": f"{base_url}/repos/{repo_full}/commits/{c.sha}",
                "parents": [{"sha": p} for p in c.parents],
            }
            for c in compare.commits
        ],
        "files": files,
    }


def ref_json(repo_full: str, ref_name: str, sha: str, base_url: str) -> dict[str, Any]:
    return {
        "ref": ref_name,
        "url": f"{base_url}/repos/{repo_full}/git/{ref_name}",
        "object": {"sha": sha, "type": "commit"},
    }


def check_run_json(repo_full: str, run: CheckRun, base_url: str) -> dict[str, Any]:
    return {
        "id": run.id,
        "name": run.name,
        "status": run.status,
        "conclusion": run.conclusion,
        "details_url": f"{base_url}/{repo_full}/runs/{run.id}",
        "head_sha": run.head_sha,
    }


def lever_json(lever: Lever) -> dict[str, Any]:
    return {
        "kind": lever.kind.value,
        "repo": lever.repo,
        "number": lever.number,
        "remaining": lever.remaining,
        "message": lever.message,
        "branch": lever.branch,
        "pattern": lever.pattern,
        "method": lever.method.value if lever.method is not None else None,
        "state": lever.state.value if lever.state is not None else None,
        "seconds": lever.seconds,
        "rules": lever.rules.model_dump() if lever.rules is not None else None,
    }


def installation_json(installation: MockInstallation) -> dict[str, Any]:
    suspended = installation.suspended_at
    return {
        "id": installation.installation_id,
        "app_id": installation.app_id,
        "permissions": installation.permissions,
        "suspended_at": _ts(suspended) if suspended is not None else None,
    }


def access_token_json(token: MockToken) -> dict[str, Any]:
    expires = token.expires_at
    return {
        "token": token.value,
        "expires_at": _ts(expires) if expires is not None else None,
        "permissions": token.permissions,
    }


#: The ruleset every armed ``branch_rules`` reports its rules under.
_RULESET_ID = 1


def branch_rules_json(repo_full: str, spec: BranchRuleSpec) -> list[dict[str, Any]]:
    """GitHub's ``GET …/rules/branches/{branch}``: one entry per active rule."""
    source = {"ruleset_source_type": "Repository", "ruleset_source": repo_full, "ruleset_id": _RULESET_ID}
    rules: list[dict[str, Any]] = []
    if spec.linear_history:
        rules.append({"type": "required_linear_history", **source})
    if spec.required_signatures:
        rules.append({"type": "required_signatures", **source})
    if spec.required_approving_review_count:
        rules.append(
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": spec.required_approving_review_count,
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                },
                **source,
            }
        )
    if spec.required_checks:
        rules.append(
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": name} for name in spec.required_checks],
                    "strict_required_status_checks_policy": False,
                },
                **source,
            }
        )
    return rules


def branch_json(repo_full: str, branch: str, sha: str, spec: BranchRuleSpec | None, base_url: str) -> dict[str, Any]:
    """GitHub's ``GET …/branches/{branch}``. Classic protection shows as ``protected`` with
    its required checks; a ruleset leaves the branch unprotected here."""
    classic = spec is not None and spec.source == "classic"
    contexts = list(spec.required_checks) if spec is not None and classic else []
    return {
        "name": branch,
        "commit": {"sha": sha, "url": f"{base_url}/repos/{repo_full}/commits/{sha}"},
        "protected": classic,
        "protection": {
            "enabled": classic,
            "required_status_checks": {
                "enforcement_level": "non_admins" if contexts else "off",
                "contexts": contexts,
                "checks": [{"context": name, "app_id": None} for name in contexts],
            },
        },
        "protection_url": f"{base_url}/repos/{repo_full}/branches/{branch}/protection",
    }
