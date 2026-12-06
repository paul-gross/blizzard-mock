"""Backlog planning is a pure function of its documents and a read-only snapshot."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from itertools import pairwise

import pytest

from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    Difference,
    Document,
    plan_application,
)
from blizzard_mock.mock_data.domain.fixture.backlog import (
    BacklogHandler,
    BacklogSnapshot,
    ForgeItem,
    Group,
    HubItemSnapshot,
    HubWorkItem,
    SeedResult,
    pack,
    shell_references,
)
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry
from blizzard_mock.mock_data.domain.fixture.prefix import prefix_fixtures
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture
from blizzard_mock.mock_data.internal.fixture_locations import fixture_locations

INSTANT = datetime(2026, 3, 1, tzinfo=UTC)


class Reader:
    """A snapshot and a forge that holds ``held`` by key; every check is recorded."""

    def __init__(
        self,
        snapshot: BacklogSnapshot,
        held: Mapping[str, SeedResult] | None = None,
        hub: HubItemSnapshot | None = None,
    ) -> None:
        self.value = snapshot
        self.held = dict(held or {})
        self.hub = hub or HubItemSnapshot({"default": "p_1"}, {"standard": "u_1"}, {})
        self.checks: list[list[ForgeItem]] = []
        self.requested: tuple[frozenset[str], frozenset[str]] | None = None
        self.hub_requested: frozenset[str] | None = None

    def hub_items(self, keys: frozenset[str]) -> HubItemSnapshot:
        self.hub_requested = keys
        return self.hub

    def snapshot(self, repositories: frozenset[str], people: frozenset[str]) -> BacklogSnapshot:
        self.requested = (repositories, people)
        return self.value

    def check(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]:
        self.checks.append(list(items))
        keys = [
            f"{item['repo']}/{item['name']}" if item["op"] == "label" else str(item["key"])
            for item in items
            if item["op"] != "comment"
        ]
        return [self.held.get(key, SeedResult(key, True)) for key in keys]


def document(body: str, source: str = "backlog.yaml") -> Document:
    text = f"fixture: 1\nkind: backlog\nname: example\n{body}"
    lines = fixture_locations(text, source).lines

    def line_for(path: tuple[str | int, ...]) -> int:
        while path not in lines and path:
            path = path[:-1]
        return lines.get(path, 1)

    return Document(source, parse_fixture(text, source, {}), line_for)


def snapshot(
    ledger: Mapping[tuple[str, str], LedgerEntry] | None = None, *, absent: frozenset[str] = frozenset()
) -> BacklogSnapshot:
    return BacklogSnapshot(
        {"toy-api": "blizzard/toy-api"}, {"dana": "dana", "lee": "lee-user"}, ledger or {}, INSTANT, absent
    )


def plan(documents: list[Document], reader: Reader, prefix: str = "", cap: int = 100) -> ApplicationPlan:
    return plan_application(documents, {"backlog": BacklogHandler(reader, cap=cap)}, prefix)


def done(kind: str, key: str, minted: str) -> LedgerEntry:
    return LedgerEntry("", kind, key, "forge", minted, None, "done", "old")


BACKLOG = """labels:
  - {repo: toy-api, names: [bug, triage]}
issues:
  - key: checkout-500
    repo: toy-api
    title: Checkout fails
    body: {generate: {paragraphs: 2}}
    labels: [bug]
    author: dana
    comments:
      generate: {comments: 3, authors: [dana, lee]}
  - key: closed-one
    repo: toy-api
    title: Closed
    body: Done.
    author: lee
    at: "2026-01-01T00:00:00Z"
    state: closed
    state_reason: not_planned
    comments:
      - {author: lee, body: First}
"""


def test_first_plan_creates_labels_and_issues_with_their_threads_in_one_check() -> None:
    reader = Reader(snapshot())

    result = plan([document(BACKLOG)], reader)

    assert [(item.kind, item.key, item.action) for item in result.intentions] == [
        ("label", "blizzard/toy-api/bug", "create"),
        ("label", "blizzard/toy-api/triage", "create"),
        ("issue", "checkout-500", "create"),
        ("issue", "closed-one", "create"),
    ]
    assert result.differences == ()
    assert reader.requested == (frozenset({"toy-api"}), frozenset({"dana", "lee"}))
    [items] = reader.checks
    assert [item["op"] for item in items] == [
        "label",
        "label",
        "issue",
        "comment",
        "comment",
        "comment",
        "issue",
        "comment",
    ]
    issue = items[2]
    assert issue["repo"] == "blizzard/toy-api"
    assert issue["author"] == "dana"
    assert issue["labels"] == ["bug"]
    assert "state_reason" not in issue
    assert str(issue["body"]).count("\n\n") == 1
    assert [comment["author"] for comment in items[3:6]] == ["dana", "lee-user", "dana"]
    assert all(str(issue["at"]) < str(comment["at"]) < INSTANT.isoformat() for comment in items[3:6])
    closed = items[6]
    assert (closed["author"], closed["state"], closed["state_reason"]) == ("lee-user", "closed", "not_planned")
    assert closed["at"] == "2026-01-01T00:00:00+00:00"
    assert items[7] == {
        "op": "comment",
        "issue_key": "closed-one",
        "author": "lee-user",
        "at": "2026-02-28T00:00:00+00:00",
        "body": "First",
    }
    assert result.intentions[2].context["items"] == tuple(items[2:6])


def test_expansion_is_deterministic_and_seeded_by_prefix() -> None:
    first, second, prefixed = Reader(snapshot()), Reader(snapshot()), Reader(snapshot())
    plan([document(BACKLOG)], first)
    plan([document(BACKLOG)], second)
    plan([document(BACKLOG)], prefixed, "p1-")
    assert first.checks == second.checks
    assert prefixed.checks[0][2]["key"] == "p1-checkout-500"
    assert prefixed.checks[0][2]["body"] != first.checks[0][2]["body"]


def test_held_items_adopt_unless_recorded_and_differences_name_the_field() -> None:
    held = {
        "blizzard/toy-api/bug": SeedResult("blizzard/toy-api/bug", False),
        "checkout-500": SeedResult("checkout-500", False, 7, {"title": "Other", "comments": 5}),
        "closed-one": SeedResult("closed-one", False, 8),
    }
    ledger = {("label", "blizzard/toy-api/bug"): done("label", "blizzard/toy-api/bug", "blizzard/toy-api/bug")}

    result = plan([document(BACKLOG)], Reader(snapshot(ledger), held))

    assert [(item.key, item.action) for item in result.intentions] == [
        ("blizzard/toy-api/bug", "unchanged"),
        ("blizzard/toy-api/triage", "create"),
        ("checkout-500", "unreconciled"),
        ("closed-one", "adopt"),
    ]
    assert result.intentions[3].context == {"batch": 0, "minted_id": "blizzard/toy-api#8"}
    assert result.differences == (
        Difference("issue", "checkout-500", "title", "Other", "Checkout fails"),
        Difference("issue", "checkout-500", "comments", 5, 3),
    )


def test_recorded_issue_whose_number_moved_is_adopted_again() -> None:
    held = {"closed-one": SeedResult("closed-one", False, 9)}
    ledger = {("issue", "closed-one"): done("issue", "closed-one", "blizzard/toy-api#8")}
    result = plan([document(BACKLOG)], Reader(snapshot(ledger), held))
    assert next(item.action for item in result.intentions if item.key == "closed-one") == "adopt"


def test_bare_number_issue_row_is_rewritten_once_to_the_repository_qualified_id() -> None:
    held = {"closed-one": SeedResult("closed-one", False, 8)}
    old = plan([document(BACKLOG)], Reader(snapshot({("issue", "closed-one"): done("issue", "closed-one", "8")}), held))
    new_ledger = {("issue", "closed-one"): done("issue", "closed-one", "blizzard/toy-api#8")}
    new = plan([document(BACKLOG)], Reader(snapshot(new_ledger), held))

    assert next(item for item in old.intentions if item.key == "closed-one").action == "adopt"
    assert next(item for item in new.intentions if item.key == "closed-one").action == "unchanged"


@pytest.mark.parametrize(
    ("old", "new", "line", "message"),
    [
        ("names: [bug, triage]", "names: [triage]", 11, "label bug is not declared for repository toy-api"),
        ("labels: [bug]", "labels: [triage, wontfix]", 11, "label wontfix is not declared for repository toy-api"),
        ("author: dana", "author: nobody", 12, "unresolved person reference nobody"),
        ("authors: [dana, lee]", "authors: [dana, nobody]", 14, "unresolved person reference nobody"),
        ("repo: toy-api\n    title: Checkout", "repo: nowhere\n    title: Checkout", 8, "unresolved repository"),
    ],
)
def test_refusals_name_the_reference_line(old: str, new: str, line: int, message: str) -> None:
    reader = Reader(snapshot())
    with pytest.raises(ApplicationRefusal, match=f"backlog.yaml:{line}: {message}"):
        plan([document(BACKLOG.replace(old, new, 1))], reader)
    assert reader.checks == []


def test_label_counts_when_declared_in_another_document_or_recorded_earlier() -> None:
    issue = "issues:\n  - {key: one, repo: toy-api, title: T, body: B, labels: [bug], author: dana}\n"
    labels = document("labels:\n  - {repo: toy-api, names: [bug]}\n", "labels.yaml")
    plan([document(issue), labels], Reader(snapshot()))
    recorded = {("label", "blizzard/toy-api/bug"): done("label", "blizzard/toy-api/bug", "blizzard/toy-api/bug")}
    plan([document(issue)], Reader(snapshot(recorded)))
    held_only = {"blizzard/toy-api/bug": SeedResult("blizzard/toy-api/bug", False)}
    with pytest.raises(ApplicationRefusal, match="label bug is not declared"):
        plan([document(issue)], Reader(snapshot(), held_only))


def test_duplicate_work_key_is_refused_without_reads() -> None:
    reader = Reader(snapshot())
    twice = "issues:\n" + "  - {key: one, repo: toy-api, title: T, body: B, author: dana}\n" * 2
    with pytest.raises(ApplicationRefusal, match=r"backlog\.yaml:6: duplicate work key one"):
        plan([document(twice)], reader)
    shared = (
        "issues:\n  - {key: one, repo: toy-api, title: T, body: B, author: dana}\n"
        "hub_items:\n  - {key: one, source: hub, project: default, title: T, body: B}\n"
    )
    with pytest.raises(ApplicationRefusal, match=r"backlog\.yaml:7: duplicate work key one"):
        plan([document(shared)], reader)
    assert reader.requested is None
    assert reader.hub_requested is None


HUB = """hub_items:
  - key: intake
    source: hub
    project: default
    title: Intake
    body: Triage the queue.
"""


def pending(key: str, after_ref: int) -> LedgerEntry:
    return LedgerEntry("t_1", "hub_item", key, "hub", None, after_ref, "pending", "old")


def hub_done(key: str, chunk: str) -> LedgerEntry:
    return LedgerEntry("t_1", "hub_item", key, "hub", chunk, None, "done", "old")


def work_item(ref: str, chunk: str, *, title: str = "Intake", project: str = "p_1") -> HubWorkItem:
    return HubWorkItem(ref, project, title, "Triage the queue.", "normal", chunk, "u_1")


def hub_plan(ledger: Mapping[str, LedgerEntry], items: Sequence[HubWorkItem], body: str = HUB) -> ApplicationPlan:
    hub = HubItemSnapshot({"default": "p_1", "other": "p_2"}, {"standard": "u_1", "rush": "u_2"}, ledger, items)
    reader = Reader(snapshot(), hub=hub)
    result = plan([document(body)], reader)
    assert reader.hub_requested == frozenset({"intake"})
    assert reader.requested is None
    return result


def test_an_unrecorded_hub_item_is_created_with_its_declared_fields() -> None:
    body = HUB + "    stated_priority: high\n    urgency: rush\n"
    [item] = hub_plan({}, [], body).intentions
    assert (item.kind, item.key, item.action) == ("hub_item", "intake", "create")
    assert item.value == {"title": "Intake", "body": "Triage the queue.", "stated_priority": "high", "urgency": "rush"}
    assert item.context == {"project": "default"}


@pytest.mark.parametrize(
    ("old", "new", "line", "message"),
    [
        ("project: default", "project: nowhere", 7, "unresolved project reference nowhere"),
        ("body: Triage the queue.", "body: Triage the queue.\n    urgency: never", 10, "unresolved urgency"),
    ],
)
def test_hub_item_references_resolve_or_refuse_at_their_line(old: str, new: str, line: int, message: str) -> None:
    with pytest.raises(ApplicationRefusal, match=f"backlog.yaml:{line}: {message}"):
        hub_plan({}, [], HUB.replace(old, new))


def test_recovery_adopts_the_one_candidate_minted_since_the_counter() -> None:
    items = [
        work_item("2", "ch_before"),
        work_item("3", "ch_other_title", title="Else"),
        work_item("4", "ch_other_project", project="p_2"),
        work_item("5", "ch_recorded"),
        work_item("6", "ch_minted"),
    ]
    ledger = {"intake": pending("intake", 3), "copy": hub_done("copy", "ch_recorded")}
    [item] = hub_plan(ledger, items).intentions
    assert (item.action, item.context) == ("adopt", {"minted_id": "ch_minted"})


def test_recovery_with_no_candidate_posts_again() -> None:
    [item] = hub_plan({"intake": pending("intake", 7)}, [work_item("6", "ch_old")]).intentions
    assert item.action == "create"


def test_recovery_with_several_candidates_refuses_naming_their_refs() -> None:
    items = [work_item("9", "ch_a"), work_item("10", "ch_b")]
    with pytest.raises(
        ApplicationRefusal, match=r"backlog\.yaml:5: hub item intake has 2 recovery candidates: refs 9, 10"
    ):
        hub_plan({"intake": pending("intake", 9)}, items)


def test_a_recorded_hub_item_is_compared_and_differences_name_the_field() -> None:
    body = HUB + "    stated_priority: normal\n    urgency: rush\n"
    held = HubWorkItem("1", "p_2", "Renamed", "Triage the queue.", "normal", "ch_1", "u_1")
    result = hub_plan({"intake": hub_done("intake", "ch_1")}, [held], body)
    assert [(item.key, item.action) for item in result.intentions] == [("intake", "unreconciled")]
    assert result.differences == (
        Difference("hub_item", "intake", "title", "Renamed", "Intake"),
        Difference("hub_item", "intake", "project", "other", "default"),
        Difference("hub_item", "intake", "urgency", "standard", "rush"),
    )
    same = hub_plan({"intake": hub_done("intake", "ch_1")}, [work_item("1", "ch_1")])
    assert [item.action for item in same.intentions] == ["unchanged"]
    assert same.differences == ()


def test_a_recorded_hub_item_the_store_no_longer_holds_is_created_again() -> None:
    [item] = hub_plan({"intake": hub_done("intake", "ch_gone")}, [work_item("1", "ch_other")]).intentions
    assert item.action == "create"


def test_items_in_a_repository_this_apply_creates_are_created_unchecked() -> None:
    reader = Reader(snapshot(absent=frozenset({"blizzard/toy-api"})))
    result = plan([document(BACKLOG)], reader)
    assert reader.checks == []
    assert {item.action for item in result.intentions} == {"create"}


def test_prefix_rewrites_issue_keys_and_same_apply_references_only() -> None:
    shell = parse_fixture(
        "fixture: 1\nkind: shell\nname: s\n"
        "repositories: [{slug: toy-api, name: t, forge: mock, owner: blizzard, repo: toy-api, base_branch: main,"
        " credential: c}]\n"
        "people: [{key: dana, username: dana, display_name: D, email: d@example.test, role: admin}]\n",
        "shell.yaml",
        {},
    )
    backlog = document(BACKLOG).fixture
    repositories, people = shell_references(prefix_fixtures([shell, backlog], "p1-"))
    assert repositories == {"p1-toy-api": "blizzard/p1-toy-api"}
    assert people == {"p1-dana": "p1-dana"}
    reader = Reader(snapshot())
    result = plan([document(BACKLOG)], reader, "p1-")
    assert [item.key for item in result.intentions if item.kind == "issue"] == ["p1-checkout-500", "p1-closed-one"]
    assert reader.requested == (frozenset({"toy-api"}), frozenset({"dana", "lee"}))


def _group(key: str, size: int) -> Group:
    head: ForgeItem = {"op": "issue", "key": key, "repo": "o/r"}
    return (head, *({"op": "comment", "issue_key": key} for _ in range(size - 1)))


@pytest.mark.parametrize("sizes", [[1] * 7, [3, 3, 3], [2, 9, 1, 1], [4, 1, 4, 4, 2], [5, 5], [6]])
def test_pack_never_splits_a_group_nor_exceeds_the_cap_but_for_a_lone_oversize_group(sizes: list[int]) -> None:
    groups = [_group(f"k{index}", size) for index, size in enumerate(sizes)]
    batches = pack(groups, cap=5)
    assert [group for batch in batches for group in batch] == groups
    for batch in batches:
        total = sum(len(group) for group in batch)
        assert total <= 5 or len(batch) == 1
    for left, right in pairwise(batches):
        assert sum(len(group) for group in left) + len(right[0]) > 5


def test_batches_follow_the_cap_with_one_check_each() -> None:
    reader = Reader(snapshot())
    result = plan([document(BACKLOG)], reader, cap=4)
    assert [len(items) for items in reader.checks] == [2, 4, 2]
    assert [item.context["batch"] for item in result.intentions] == [0, 0, 1, 2]
