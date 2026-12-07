"""Activity delivery planning against read-only snapshots: the pull-request, bounce and escalation refusals at their
line, each pull request expanded into its forge seed item, and the forge's answer reconciled."""

import math
from datetime import datetime, timedelta
from typing import Any, cast

import pytest

from blizzard_mock.mock_data.domain.fixture.activity import ActivityHandler
from blizzard_mock.mock_data.domain.fixture.activity.delivery import PlannedPull
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, ApplicationRefusal, plan_application
from blizzard_mock.mock_data.domain.fixture.backlog import BATCH_ITEMS, SeedResult
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry
from tests.test_fixture_activity import NOW, BacklogStub, Reader, document, fixture, held, line_of, plan, world

#: The env every case plans against: ``r`` and ``w`` linked to the default project, landing on ``main``, on one forge.
DELIVERY: dict[str, Any] = {
    "repositories": {"r": "o/r", "w": "o/w", "loose": "o/loose"},
    "base_branches": {"r": "main", "w": "main", "loose": "main"},
    "project_repositories": {"default": frozenset({"r", "w"})},
    "repository_forges": {"r": "gh", "w": "gh", "loose": "gh"},
    "forge_bases": {"gh": "http://127.0.0.1:9000"},
}

DELIVERING = (
    "  - {key: c, work: [i1], status: delivering, node: deliver, runner: box, history: [{node: build, at: -3h}, {node: signoff, at: -2h}], "
    "pull_requests: [{repo: r, branch: feat, state: open}]}\n"
)


def delivery_reader(**changes: Any) -> Reader:
    return Reader(world(**{**DELIVERY, **changes}))


def planned(chunks: str, reader: Reader | None = None, **changes: Any) -> ApplicationPlan:
    return plan(fixture(chunks), reader or delivery_reader(**changes))


def refused_at(chunk: str, needle: str, match: str, **changes: Any) -> None:
    """The chunk is refused naming ``match`` at the line holding ``needle``, before the forge is asked anything."""
    text = fixture(chunk)
    reader = delivery_reader(**changes)
    with pytest.raises(ApplicationRefusal, match=rf"activity\.yaml:{line_of(text, needle)}: .*{match}"):
        plan(text, reader)
    assert reader.checked == []


def pulls_of(result: ApplicationPlan, key: str = "c") -> tuple[PlannedPull, ...]:
    [item] = [item for item in result.intentions if item.key == key]
    return cast(tuple[PlannedPull, ...], item.context["pulls"])


@pytest.mark.parametrize(
    ("chunk", "needle", "match"),
    [
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: delivering\n    node: build\n    runner: box\n"
            "    pull_requests: [{repo: r, branch: feat, state: open}]\n",
            "node: build",
            "a delivering chunk stands at a node with action land",
            id="delivering-off-land",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    repositories: [r, w]\n    status: delivering\n    node: deliver\n"
            "    runner: box\n    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n"
            "    pull_requests: [{repo: r, branch: feat, state: open}]\n",
            "status: delivering",
            "has a pull request in o/w",
            id="delivering-missing-repository",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
            "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests: [{repo: r, branch: feat, state: merged}]\n",
            "status: delivering",
            "has an open pull request",
            id="delivering-none-open",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: open}\n",
            "state: open",
            "open pull request's chunk stands at a node with action land",
            id="open-off-land",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: done\n    runner: box\n"
            "    history: [{node: build, at: -2h}, {node: twice, at: -1h, choice: a}]\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: open}\n",
            "state: open",
            "a done chunk holds no open pull request",
            id="open-on-done",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
            "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: open, checks: passed}\n",
            "checks: passed",
            "open pull request's checks are pending",
            id="open-checks-passed",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: merged}\n",
            "state: merged",
            "merged pull request's chunk stands at, or has visited",
            id="merged-never-landed",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
            "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: open}\n"
            "      - {repo: w, branch: feat, state: merged, checks: pending}\n",
            "checks: pending",
            "a merged pull request has no pending checks",
            id="merged-checks-pending",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: delivering\n    node: deliver\n    runner: box\n"
            "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: open}\n      - {repo: w, branch: feat, state: closed}\n",
            "state: closed",
            "a delivering chunk holds no closed pull request",
            id="closed-on-delivering",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: closed, checks: pending}\n",
            "checks: pending",
            "a closed pull request has no pending checks",
            id="closed-checks-pending",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    pull_requests:\n"
            "      - {repo: loose, branch: feat, state: closed}\n",
            "repo: loose",
            "repository loose is not linked to project default",
            id="repository-unlinked",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    pull_requests:\n"
            "      - {repo: r, branch: one, state: closed}\n      - {repo: r, branch: two, state: closed}\n",
            "branch: two",
            "repository r already has pull request 0 of this chunk",
            id="repository-twice",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    artifacts:\n"
            "      - {name: x, kind: git_commit, node: build, repo: r, branch: feat}\n",
            "kind: git_commit",
            "names branch feat of r, which no pull request of this chunk has",
            id="git-commit-without-pull",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: running\n    node: build\n    runner: box\n    bounces:\n"
            "      - {cause: conflict, at: -3h}\n      - {cause: nonsense, at: -2h}\n",
            "nonsense",
            "bounce cause nonsense is neither a choice of a node with action land nor poll-timeout",
            id="bounce-cause",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    status: needs_human\n    node: build\n    runner: box\n"
            "    escalation: {cause: bounce-cap, at: -1m}\n",
            "bounce-cap",
            "a bounce-cap escalation is made at a node with action land",
            id="bounce-cap-off-land",
        ),
        pytest.param(
            "  - key: c\n    work: [i1]\n    repositories: [r, w]\n    status: delivering\n    node: deliver\n"
            "    runner: box\n    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    pull_requests:\n"
            "      - {repo: r, branch: feat, state: merged, at: -150m}\n      - {repo: w, branch: feat, state: open}\n",
            "at: -150m",
            "a merged pull request lands no sooner than its chunk enters a node with action land",
            id="landing-before-land-visit",
        ),
    ],
)
def test_each_delivery_refusal_names_its_line_before_the_forge_is_asked(chunk: str, needle: str, match: str) -> None:
    refused_at(chunk, needle, match)


def test_a_fast_forward_repository_holds_no_open_pull_request() -> None:
    refused_at(DELIVERING, "status: delivering", "lands fast-forward", landing_policies={"r": "fast-forward"})


def test_a_branch_two_chunks_declare_in_one_repository_is_refused_at_the_second() -> None:
    chunks = (
        "  - {key: a, work: [i1], status: running, node: build, runner: box, "
        "pull_requests: [{repo: r, branch: feat, state: closed}]}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box, "
        "pull_requests: [{repo: r, branch: feat, state: closed}]}\n"
    )
    refused_at(chunks, "key: b", "branch feat of r is already declared by chunk a")


def bounce_capped(bounces: int) -> str:
    listed = ", ".join(f"{{cause: conflict, at: -{60 - minute}m}}" for minute in range(bounces))
    return (
        "  - key: c\n    work: [i1]\n    status: needs_human\n    node: deliver\n    runner: box\n"
        "    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]\n    escalation: {cause: bounce-cap, at: -1m}\n"
        f"    bounces: [{listed}]\n"
    )


def test_a_bounce_cap_escalation_plans_one_bounce_past_the_cap_and_is_refused_at_it() -> None:
    [item] = planned(bounce_capped(6)).intentions
    assert item.action == "create"
    refused_at(bounce_capped(5), "bounce-cap", "follows more than 5 bounces at node deliver, not 5")


def test_a_pull_request_takes_its_api_base_from_a_forge_declared_in_the_same_apply() -> None:
    shell = document(
        "fixture: 1\nkind: shell\nname: s\nforges: [{slug: fresh, kind: github, api_base: 'http://127.0.0.1:9100/'}]\n"
        "repositories: [{slug: r, name: r, forge: fresh, owner: o, repo: r, base_branch: main, credential: c}]\n",
        "shell.yaml",
    )
    reader = delivery_reader(repository_forges={}, forge_bases={})
    result = plan_application(
        [document(fixture(DELIVERING)), shell], {"activity": ActivityHandler(reader), "shell": BacklogStub()}
    )
    [pull] = pulls_of(result)
    assert pull.api_base == "http://127.0.0.1:9100"


def test_a_delivering_chunks_open_pull_request_is_sent_with_stable_defaults_and_checks_pending() -> None:
    reader = delivery_reader(repository_branches={"default": {"r": "trunk"}})
    result = planned(DELIVERING, reader)
    [item] = result.intentions
    assert item.action == "create"
    [pull] = pulls_of(result)
    assert (pull.key, pull.repo, pull.base, pull.state, pull.held) == ("c/o/r", "o/r", "trunk", "open", None)
    sent = dict(pull.item)
    assert {name: sent[name] for name in ("op", "repo", "branch", "title", "body", "author", "checks")} == {
        "op": "pull",
        "repo": "o/r",
        "branch": "feat",
        "title": "feat",
        "body": "",
        "author": "blizzard-fixture",
        "checks": "pending",
    }
    [commit] = cast(list[dict[str, object]], sent["commits"])
    assert commit["files"] == {".blizzard-fixture/c": "c\n"}
    assert reader.checked == [[pull.item]]
    again = planned(DELIVERING, repository_branches={"default": {"r": "trunk"}})
    assert {k: v for k, v in pulls_of(again)[0].item.items() if k != "at"} == {
        k: v for k, v in sent.items() if k != "at"
    }


def test_a_pull_request_commits_relative_time_counts_from_the_apply_instant_not_the_pull_requests() -> None:
    declared = (
        "state: open, at: -4h, commits: ["
        "{message: one, author: dana, at: -1h, files: {a: x}}, {message: two, author: dana, at: now, files: {b: y}}]"
    )
    reader = delivery_reader()
    [pull] = pulls_of(planned(DELIVERING.replace("state: open", declared), reader))
    commits = cast(list[dict[str, str]], pull.item["commits"])
    assert [datetime.fromisoformat(commit["at"]) for commit in commits] == [NOW - timedelta(hours=1), NOW]


def test_a_pull_request_lands_on_the_repositorys_base_branch_when_the_project_overrides_none() -> None:
    [pull] = pulls_of(planned(DELIVERING))
    assert pull.base == "main"


def test_a_pull_request_the_forge_holds_in_another_state_leaves_its_chunk_and_those_after_it_unwritten() -> None:
    reader = delivery_reader()
    reader.pulls = {"c/o/r": SeedResult("c/o/r", False, 7, {"state": "merged"}, "abc")}
    chunks = DELIVERING + "  - {key: d, work: [i2], status: not_ready, after: [c]}\n"
    result = planned(chunks, reader)
    assert [(item.key, item.action) for item in result.intentions] == [("c", "unreconciled"), ("d", "unreconciled")]
    assert [(d.key, d.field, d.env, d.fixture) for d in result.differences] == [
        ("c", "pull_requests.0.state", "merged", "open"),
        ("d", "after.0", None, "c"),
    ]


def test_a_pull_request_the_forge_already_holds_as_declared_carries_its_number_and_head() -> None:
    reader = delivery_reader()
    reader.pulls = {"c/o/r": SeedResult("c/o/r", False, 7, {}, "abc")}
    [pull] = pulls_of(planned(DELIVERING, reader))
    assert pull.held is not None and (pull.held.number, pull.held.head_sha) == (7, "abc")


def test_a_held_chunks_declared_pull_request_the_forge_lacks_is_a_difference() -> None:
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    reader = delivery_reader(chunks={"c": entry}, held=frozenset({"ch_1"}))
    reader.chunks = {"ch_1": held()}
    chunk = (
        "  - {key: c, work: [i1], status: running, node: build, runner: box, "
        "pull_requests: [{repo: r, branch: feat, state: closed}]}\n"
    )
    result = planned(chunk, reader)
    assert ("c", "pull_requests.0", None, "closed") in [(d.key, d.field, d.env, d.fixture) for d in result.differences]


def test_n_pull_requests_take_one_check_request_per_batch() -> None:
    count = BATCH_ITEMS + 1
    chunks = "".join(
        f"  - {{key: c{index}, work: [i1], status: done, history: [{{node: deliver, at: -1h}}], "
        f"pull_requests: [{{repo: r, branch: b{index}, state: merged}}]}}\n"
        for index in range(count)
    )
    reader = delivery_reader()
    result = planned(chunks, reader)
    assert len(reader.checked) == math.ceil(count / BATCH_ITEMS)
    assert sum(len(batch) for batch in reader.checked) == count
    assert [pull.batch for item in result.intentions for pull in pulls_of(result, item.key)] == [0] * BATCH_ITEMS + [1]
