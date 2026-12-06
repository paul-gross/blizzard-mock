"""The ``branch_rules`` lever: its two reads and its refusals at merge (``blizzard-mock:unit-test``)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from blizzard_mock.forge.domain.clock import FixedClock
from tests.forge_apps_world import arm_lever, install, mint_token, tok
from tests.forge_world import REPO, START, forge, open_pull, sha_of

RULES = f"/repos/{REPO}/rules/branches/main"
BRANCH = f"/repos/{REPO}/branches/main"
HEADER = "Repository rule violations found\n\n"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[tuple[TestClient, FixedClock]]:
    clock = FixedClock(START)
    with forge(tmp_path, clock) as client:
        yield client, clock


@pytest.fixture
def client(world: tuple[TestClient, FixedClock]) -> TestClient:
    return world[0]


def _rules(client: TestClient, branch: str = "main", **rules: Any) -> None:
    arm_lever(client, "branch_rules", repo=REPO, branch=branch, rules=rules)


def _merge(client: TestClient, head: str, method: str) -> tuple[int, str]:
    owner = REPO.split("/")[0]
    existing = client.get(f"/repos/{REPO}/pulls", params={"head": f"{owner}:{head}", "state": "open"}).json()
    number = existing[0]["number"] if existing else open_pull(client, head)["number"]
    resp = client.put(f"/repos/{REPO}/pulls/{number}/merge", json={"merge_method": method})
    return resp.status_code, resp.json().get("message", "")


def test_unarmed_reads_answer_no_rules_and_an_unprotected_branch(client: TestClient) -> None:
    assert client.get(RULES).json() == []
    branch = client.get(BRANCH).json()
    assert branch["name"] == "main"
    assert branch["commit"]["sha"] == sha_of(client, "main")
    assert branch["protected"] is False
    assert branch["protection"]["required_status_checks"] == {"enforcement_level": "off", "contexts": [], "checks": []}
    assert client.get(f"/repos/{REPO}/branches/nope").status_code == 404


def test_a_ruleset_reads_each_rule_and_leaves_the_branch_read_unprotected(client: TestClient) -> None:
    _rules(
        client,
        linear_history=True,
        required_signatures=True,
        required_approving_review_count=2,
        required_checks=["build", "lint"],
    )
    rules = {rule["type"]: rule for rule in client.get(RULES).json()}
    assert set(rules) == {"required_linear_history", "required_signatures", "pull_request", "required_status_checks"}
    assert rules["pull_request"]["parameters"]["required_approving_review_count"] == 2
    checks = rules["required_status_checks"]["parameters"]["required_status_checks"]
    assert checks == [{"context": "build"}, {"context": "lint"}]
    assert rules["required_linear_history"]["ruleset_source"] == REPO
    assert client.get(BRANCH).json()["protected"] is False
    assert client.get(f"/repos/{REPO}/rules/branches/feature").json() == []


def test_classic_protection_reads_its_required_checks_on_the_branch_only(client: TestClient) -> None:
    _rules(client, source="classic", required_checks=["build"])
    assert client.get(RULES).json() == []
    branch = client.get(BRANCH).json()
    assert branch["protected"] is True
    assert branch["protection"]["required_status_checks"]["contexts"] == ["build"]
    assert branch["protection"]["required_status_checks"]["checks"] == [{"context": "build", "app_id": None}]
    assert _merge(client, "ahead", "merge") == (405, 'Required status check "build" is expected.')


def test_linear_history_refuses_only_the_merge_method(client: TestClient) -> None:
    _rules(client, linear_history=True)
    assert _merge(client, "ahead", "merge") == (405, HEADER + "This branch must not contain merge commits.")
    assert _merge(client, "ahead", "squash")[0] == 200
    assert _merge(client, "ahead2", "rebase")[0] == 200


def test_signatures_refuse_every_method(client: TestClient) -> None:
    _rules(client, required_signatures=True)
    for method in ("merge", "squash", "rebase"):
        assert _merge(client, "ahead", method) == (405, HEADER + "Commits must have verified signatures.")


def test_review_refuses_with_the_required_count(client: TestClient) -> None:
    _rules(client, required_approving_review_count=1)
    expected = HEADER + "At least 1 approving review is required by reviewers with write access."
    assert _merge(client, "ahead", "squash") == (405, expected)
    _rules(client, required_approving_review_count=2)
    assert _merge(client, "ahead", "squash")[1].endswith(
        "At least 2 approving reviews are required by reviewers with write access."
    )


def test_a_required_check_refuses_until_it_succeeds_on_the_head(client: TestClient) -> None:
    _rules(client, required_checks=["build"])
    assert _merge(client, "ahead", "squash") == (405, HEADER + 'Required status check "build" is expected.')
    checks = {"repo": REPO, "ref": "ahead"}
    arm_lever(client, "ref_checks", **checks, checks=[{"name": "build", "status": "pending"}])
    assert _merge(client, "ahead", "squash")[1] == HEADER + 'Required status check "build" is in progress.'
    arm_lever(client, "ref_checks", **checks, checks=[{"name": "build", "status": "failed"}])
    assert _merge(client, "ahead", "squash")[1] == HEADER + 'Required status check "build" is failing.'
    arm_lever(client, "ref_checks", **checks, checks=[{"name": "build", "status": "success"}])
    assert _merge(client, "ahead", "squash")[0] == 200


def test_a_required_check_is_met_by_a_commit_status(client: TestClient) -> None:
    _rules(client, required_checks=["deploy"])
    arm_lever(client, "ref_statuses", repo=REPO, ref="ahead", statuses=[{"context": "deploy", "state": "success"}])
    assert _merge(client, "ahead", "squash")[0] == 200


def test_several_broken_rules_are_named_together(client: TestClient) -> None:
    _rules(client, linear_history=True, required_signatures=True, required_checks=["build"])
    assert _merge(client, "ahead", "merge") == (
        405,
        HEADER
        + "This branch must not contain merge commits.\n\n"
        + "Commits must have verified signatures.\n\n"
        + 'Required status check "build" is expected.',
    )


def test_rules_cover_only_their_branch_and_clear(client: TestClient) -> None:
    _rules(client, branch="feature", required_signatures=True)
    assert _merge(client, "ahead", "merge")[0] == 200
    _rules(client, required_signatures=True)
    client.delete("/_levers/branch_rules", params={"repo": REPO, "branch": "main"})
    assert client.get(RULES).json() == []
    assert _merge(client, "ahead2", "squash")[0] == 200


def test_the_lever_requires_its_scope_and_rules(client: TestClient) -> None:
    assert client.post("/_levers/branch_rules", json={"repo": REPO, "branch": "main"}).status_code == 422
    assert client.post("/_levers/branch_rules", json={"repo": REPO, "rules": {}}).status_code == 422


def test_strict_tokens_hold_the_rules_read_to_metadata_and_the_branch_read_to_contents(
    world: tuple[TestClient, FixedClock],
) -> None:
    client, clock = world
    install(client, {"metadata": "read", "contents": "read", "issues": "read"})
    arm_lever(client, "strict_tokens")
    assert client.get(RULES).status_code == 401
    assert client.get(BRANCH).status_code == 401
    narrow = mint_token(client, clock, {"issues": "read"})
    assert client.get(RULES, headers=tok(narrow)).status_code == 200
    denied = client.get(BRANCH, headers=tok(narrow))
    assert denied.status_code == 403
    assert denied.headers["X-Accepted-GitHub-Permissions"] == "contents=read"
    reader = mint_token(client, clock, {"contents": "read"})
    assert client.get(BRANCH, headers=tok(reader)).status_code == 200
