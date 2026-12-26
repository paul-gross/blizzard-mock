"""Shell planning against authoritative read-only snapshots."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest

from blizzard_mock.mock_data.domain.fixture.application import ApplicationRefusal, Document, plan_application
from blizzard_mock.mock_data.domain.fixture.shell import ShellHandler, ShellSnapshot
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture


class Reader:
    def __init__(self, snapshot: ShellSnapshot):
        self.value = snapshot
        self.keys: frozenset[tuple[str, str]] | None = None

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        self.keys = keys
        return self.value


def document(body: str, source: str = "shell.yaml") -> Document:
    fixture = parse_fixture(f"fixture: 1\nkind: shell\nname: example\n{body}", source, {})
    return Document(source, fixture, lambda path: 17 if path else 1)


def snapshot(
    config: Mapping[str, object] | None = None,
    *,
    ledger: frozenset[tuple[str, str]] = frozenset(),
    secrets: frozenset[str] = frozenset(),
    credentials: frozenset[str] = frozenset(),
) -> ShellSnapshot:
    return ShellSnapshot(config or {}, credentials, secrets, ledger)


def plan(documents: list[Document], state: ShellSnapshot, prefix: str = ""):
    return plan_application(documents, {"shell": ShellHandler(Reader(state))}, prefix)


def test_person_adoption_missing_membership_and_role_difference():
    fixture = document(
        "people: [{key: alice, username: alice, display_name: Alice, email: ALICE@example.com, role: admin}]\n"
    )
    user = {"id": "u1", "username": "alice", "display_name": "Alice", "email": "alice@example.com"}
    state = ShellSnapshot({}, frozenset(), frozenset(), frozenset(), users=(user,))
    result = plan([fixture], state)
    assert result.intentions[0].action == "adopt"
    assert result.intentions[0].context == {"id": "u1", "membership_missing": True}
    state = ShellSnapshot(
        {}, frozenset(), frozenset(), frozenset(), users=(user,), memberships=({"user_id": "u1", "role": "guest"},)
    )
    result = plan([fixture], state)
    assert result.intentions[0].action == "unreconciled"
    assert [(d.field, d.env, d.fixture) for d in result.differences] == [("role", "guest", "admin")]


@pytest.mark.parametrize(
    ("field", "held", "expected"),
    [("display_name", "Old Alice", "Alice"), ("email", "old@example.com", "alice@example.com")],
)
def test_person_field_difference_is_unreconciled(field: str, held: str, expected: str):
    fixture = document(
        "people: [{key: alice, username: alice, display_name: Alice, email: ALICE@example.com, role: admin}]\n"
    )
    user = {"id": "u1", "username": "alice", "display_name": "Alice", "email": "alice@example.com", field: held}
    state = ShellSnapshot(
        {}, frozenset(), frozenset(), frozenset(), users=(user,), memberships=({"user_id": "u1", "role": "admin"},)
    )
    result = plan([fixture], state)
    assert [i.action for i in result.intentions] == ["unreconciled"]
    assert [(d.kind, d.key, d.field, d.env, d.fixture) for d in result.differences] == [
        ("person", "alice", field, held, expected)
    ]


def test_person_email_collision_names_both_users():
    fixture = document("people: [{key: bob, username: bob, display_name: Bob, email: HELD@example.com, role: guest}]\n")
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        users=({"id": "u1", "username": "alice", "email": "held@example.com"},),
    )
    with pytest.raises(ApplicationRefusal, match=r"alice.*bob"):
        plan([fixture], state)


def test_revoked_membership_is_missing_not_a_role_difference():
    fixture = document(
        "people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]\n"
    )
    user = {"id": "u1", "username": "alice", "display_name": "Alice", "email": "alice@example.com"}
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset({("person", "alice")}),
        users=(user,),
        memberships=({"user_id": "u1", "role": None},),
    )
    result = plan([fixture], state)
    assert not result.differences
    assert result.intentions[0].action == "unchanged"
    assert result.intentions[0].context["membership_missing"] is True


def test_invitation_planning_uses_snapshot_instant():
    fixture = document("invitations: [{key: invite, email: user@example.com, role: guest, at: now}]\n")
    instant = datetime(2024, 1, 1, tzinfo=UTC)
    held = {
        "invitation_id": "i1",
        "email": "user@example.com",
        "role": "guest",
        "created_at": instant,
        "expires_at": instant + timedelta(days=7),
    }
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        invitations=(held,),
        store_ids={("invitation", "invite"): "i1"},
        instant=instant,
    )
    first = plan([fixture], state)
    assert first == plan([fixture], state)
    assert not first.differences


@pytest.mark.parametrize(
    ("field", "held", "expected"),
    [("email", "old@example.com", "user@example.com"), ("role", "admin", "guest")],
)
def test_invitation_field_difference_is_unreconciled(field: str, held: str, expected: str):
    fixture = document("invitations: [{key: invite, email: USER@example.com, role: guest, at: now}]\n")
    invitation = {"invitation_id": "i1", "email": "user@example.com", "role": "guest", field: held}
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        invitations=(invitation,),
        store_ids={("invitation", "invite"): "i1"},
        instant=datetime(2024, 1, 1, tzinfo=UTC),
    )
    result = plan([fixture], state)
    assert [i.action for i in result.intentions] == ["unreconciled"]
    assert [(d.kind, d.key, d.field, d.env, d.fixture) for d in result.differences] == [
        ("invitation", "invite", field, held, expected)
    ]


def test_invitation_absolute_times_are_still_compared():
    fixture = document(
        "invitations: [{key: invite, email: user@example.com, role: guest, "
        "at: '2024-01-01T00:00:00Z', expires: '2024-01-08T00:00:00Z'}]\n"
    )
    held = {
        "invitation_id": "i1",
        "email": "user@example.com",
        "role": "guest",
        "created_at": datetime(2024, 1, 2, tzinfo=UTC),
        "expires_at": datetime(2024, 1, 9, tzinfo=UTC),
    }
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        invitations=(held,),
        store_ids={("invitation", "invite"): "i1"},
    )
    assert [d.field for d in plan([fixture], state).differences] == ["created_at", "expires_at"]


@pytest.mark.parametrize(
    ("users", "store_ids", "message"),
    [
        (({"id": "other", "username": "alice", "email": "alice@example.com"},), {}, "other"),
        (({"id": "reserved", "username": "bob", "email": "bob@example.com"},), {}, "bob"),
        ((), {("invitation", "other"): "reserved"}, "invitation other"),
    ],
)
def test_pending_person_identity_conflicts_refused(
    users: tuple[Mapping[str, object], ...], store_ids: dict[tuple[str, str], str], message: str
) -> None:
    fixture = document(
        "people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]\n"
    )
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        users=users,
        store_ids=store_ids,
        pending_ids={("person", "alice"): "reserved"},
    )
    with pytest.raises(ApplicationRefusal, match=message):
        plan([fixture], state)


def test_pending_person_identity_cannot_name_an_invitation_row():
    fixture = document(
        "people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]\n"
    )
    state = ShellSnapshot(
        {},
        frozenset(),
        frozenset(),
        frozenset(),
        invitations=({"invitation_id": "reserved"},),
        pending_ids={("person", "alice"): "reserved"},
    )
    with pytest.raises(ApplicationRefusal, match="identity reserved conflicts with an invitation"):
        plan([fixture], state)


def test_retired_secret_is_refused_before_writing():
    state = ShellSnapshot({}, frozenset(), frozenset(), frozenset(), frozenset({"token"}))
    with pytest.raises(ApplicationRefusal, match=r"shell.yaml:17: secret token is retired"):
        plan([document("secrets: [{name: token, value: private}]\n")], state)


def test_builtin_hub_source_resolves_but_cannot_be_declared():
    state = ShellSnapshot({}, frozenset(), frozenset(), frozenset(), builtin_sources=frozenset({"hub"}))
    result = plan([document("projects: [{slug: p, name: P, sources: [hub]}]\n")], state)
    assert result.intentions[0].action == "create"
    assert result.intentions[0].value["sources"] == ["hub"]
    with pytest.raises(ApplicationRefusal, match="built-in source hub"):
        plan([document("work_sources: [{slug: hub, provider: github, locator: x/y, forge: f}]\n")], state)


def test_order_accumulates_across_documents_and_never_reorders_existing():
    documents = [
        document("urgencies: [{slug: first}, {slug: old}]\nurgency_order: [first, old, first]\n"),
        document("urgencies: [{slug: second}]\nurgency_order: [second, first]\n"),
    ]
    result = plan(documents, snapshot({"urgencies": [{"slug": "old"}], "urgency_order": ["old"]}))
    order = [item for item in result.intentions if item.kind == "urgency_order"]
    assert len(order) == 1
    assert order[0].value == {"urgency_order": ["old", "first", "second"]}


def test_fresh_hub_takes_the_declared_order_including_the_builtin():
    documents = [
        document("urgencies: [{slug: urgent}, {slug: standard}]\nurgency_order: [urgent, standard]\n"),
        document("urgencies: [{slug: later}]\nurgency_order: [standard, later]\n"),
    ]
    fresh = {"urgencies": [{"slug": "standard"}], "urgency_order": ["standard"]}
    result = plan(documents, snapshot(fresh))
    order = [item for item in result.intentions if item.kind == "urgency_order"]
    assert [item.value for item in order] == [{"urgency_order": ["urgent", "standard", "later"]}]
    assert result.differences == ()

    applied = {
        "urgencies": [{"slug": "standard"}, {"slug": "urgent"}, {"slug": "later"}],
        "urgency_order": ["urgent", "standard", "later"],
    }
    again = plan(documents, snapshot(applied, ledger=frozenset({("urgency", "standard")})))
    assert [item for item in again.intentions if item.kind == "urgency_order"] == []
    assert [d for d in again.differences if d.kind == "urgency_order"] == []


def test_an_order_may_name_the_builtin_without_declaring_it():
    fresh = snapshot({"urgencies": [{"slug": "standard"}], "urgency_order": ["standard"]})
    result = plan([document("urgencies: [{slug: urgent}]\nurgency_order: [urgent, standard]\n")], fresh)
    order = [item.value for item in result.intentions if item.kind == "urgency_order"]
    assert order == [{"urgency_order": ["urgent", "standard"]}]

    set_order = snapshot(
        {"urgencies": [{"slug": "standard"}, {"slug": "urgent"}], "urgency_order": ["standard", "urgent"]}
    )
    result = plan([document("urgencies: [{slug: urgent}]\nurgency_order: [urgent, standard]\n")], set_order)
    assert [(d.kind, d.env, d.fixture) for d in result.differences] == [
        ("urgency_order", ["standard", "urgent"], ["urgent", "standard"])
    ]


def test_a_new_urgency_declared_ahead_of_a_set_order_is_reported_on_every_plan():
    held = [{"slug": "standard"}, {"slug": "urgent"}]
    fixture = [document("urgencies: [{slug: critical}, {slug: urgent}]\nurgency_order: [critical, urgent, standard]\n")]
    first = plan(fixture, snapshot({"urgencies": held, "urgency_order": ["urgent", "standard"]}))
    order = [item.value for item in first.intentions if item.kind == "urgency_order"]
    assert order == [{"urgency_order": ["urgent", "standard", "critical"]}]
    expected = [("urgency_order", ["urgent", "standard", "critical"], ["critical", "urgent", "standard"])]
    assert [(d.kind, d.env, d.fixture) for d in first.differences] == expected

    applied = {"urgencies": [*held, {"slug": "critical"}], "urgency_order": ["urgent", "standard", "critical"]}
    again = plan(fixture, snapshot(applied))
    assert [item for item in again.intentions if item.kind == "urgency_order"] == []
    assert [(d.kind, d.env, d.fixture) for d in again.differences] == expected


def test_a_new_urgency_declared_after_a_set_order_is_appended_quietly():
    fixture = [document("urgencies: [{slug: urgent}, {slug: later}]\nurgency_order: [urgent, standard, later]\n")]
    state = {"urgencies": [{"slug": "standard"}, {"slug": "urgent"}], "urgency_order": ["urgent", "standard"]}
    result = plan(fixture, snapshot(state))
    order = [item.value for item in result.intentions if item.kind == "urgency_order"]
    assert order == [{"urgency_order": ["urgent", "standard", "later"]}]
    assert result.differences == ()


def test_a_held_urgency_the_set_order_leaves_out_is_reported():
    state = {
        "urgencies": [{"slug": "standard"}, {"slug": "urgent"}, {"slug": "later"}],
        "urgency_order": ["standard", "later"],
    }
    result = plan([document("urgency_order: [urgent, standard, later]\n")], snapshot(state))
    assert [item for item in result.intentions if item.kind == "urgency_order"] == []
    assert [(d.kind, d.env, d.fixture) for d in result.differences] == [
        ("urgency_order", ["standard", "later"], ["urgent", "standard", "later"])
    ]


def test_a_set_order_that_disagrees_is_left_and_reported():
    state = snapshot(
        {"urgencies": [{"slug": "standard"}, {"slug": "urgent"}], "urgency_order": ["standard", "urgent"]},
        ledger=frozenset({("urgency", "standard")}),
    )
    result = plan(
        [document("urgencies: [{slug: urgent}, {slug: standard}]\nurgency_order: [urgent, standard]\n")], state
    )
    assert [item for item in result.intentions if item.kind == "urgency_order"] == []
    assert [(d.kind, d.field, d.env, d.fixture) for d in result.differences] == [
        ("urgency_order", "urgency_order", ["standard", "urgent"], ["urgent", "standard"])
    ]


def test_declared_nested_null_and_map_compare_but_omissions_do_not():
    state = snapshot(
        {
            "urgencies": [{"slug": "high", "name": "Held", "icon": {"media_type": "image/png", "data": "abc"}}],
            "projects": [{"slug": "p", "repository_branches": {"r": "main"}, "color": "red"}],
            "repositories": [{"slug": "r"}],
            "settings": {"default_urgency": "high"},
        }
    )
    result = plan(
        [
            document("""urgencies:
  - slug: high
    icon: null
projects:
  - slug: p
    repository_branches: {}
settings: {default_urgency: null}
""")
        ],
        state,
    )
    assert [(x.kind, x.field, x.env, x.fixture) for x in result.differences] == [
        ("project", "repository_branches", {"r": "main"}, {}),
        ("urgency", "icon", {"media_type": "image/png", "data": "abc"}, None),
        ("settings", "default_urgency", "high", None),
    ]


def test_default_adoption_once_and_later_compare_with_ledger():
    fixture = document("projects: [{slug: default, name: Fixture}]\nurgencies: [{slug: standard, name: Now}]\n")
    config = {"projects": [{"slug": "default", "name": "Held"}], "urgencies": [{"slug": "standard", "name": "Old"}]}
    first = plan([fixture], snapshot(config))
    assert [(i.kind, i.action) for i in first.intentions] == [
        ("project", "adopt-default"),
        ("urgency", "adopt-default"),
    ]
    assert not first.differences
    later = plan([fixture], snapshot(config, ledger=frozenset({("project", "default"), ("urgency", "standard")})))
    assert [(d.kind, d.field) for d in later.differences] == [("project", "name"), ("urgency", "name")]
    assert all(i.action == "unreconciled" for i in later.intentions)


def test_differing_existing_record_is_adopted_once_without_hiding_differences():
    fixture = document("urgencies: [{slug: high, name: Desired}]\n")
    config = {"urgencies": [{"slug": "high", "name": "Held"}]}
    first = plan([fixture], snapshot(config))
    assert [item.action for item in first.intentions] == ["adopt", "unreconciled"]
    assert [(difference.field, difference.env, difference.fixture) for difference in first.differences] == [
        ("name", "Held", "Desired")
    ]
    later = plan([fixture], snapshot(config, ledger=frozenset({("urgency", "high")})))
    assert [item.action for item in later.intentions] == ["unreconciled"]
    assert later.differences == first.differences


def test_unprefixed_adopted_urgency_allows_settings_edit_only_when_different():
    fixture = document("urgencies: [{slug: high}]\nsettings: {default_urgency: high}\n")
    absent = plan([fixture], snapshot({"settings": {"default_urgency": "standard"}}))
    edit = next(i for i in absent.intentions if i.kind == "settings")
    assert edit.action == "edit" and edit.value == {"default_urgency": "high"}
    assert not absent.differences
    converged = plan(
        [fixture],
        snapshot(
            {"settings": {"default_urgency": "high"}, "urgencies": [{"slug": "high"}]},
            ledger=frozenset({("urgency", "high")}),
        ),
    )
    assert not any(i.kind == "settings" for i in converged.intentions)
    assert not converged.differences


def test_default_graph_is_written_alone_beside_and_apart_from_the_default_urgency():
    held = snapshot({"settings": {"default_urgency": "standard", "default_graph": "default"}})

    def edits(text: str, prefix: str = "") -> tuple[list[Mapping[str, object]], list[tuple[str, object]]]:
        result = plan([document(text)], held, prefix)
        written = [i.value for i in result.intentions if i.kind == "settings"]
        return written, [(d.field, d.fixture) for d in result.differences]

    assert edits("settings: {default_graph: lane}\n") == ([{"default_graph": "lane"}], [])
    assert edits("settings: {default_graph: null}\n") == ([], [])
    assert edits("urgencies: [{slug: high}]\nsettings: {default_urgency: high, default_graph: lane}\n") == (
        [{"default_urgency": "high", "default_graph": "lane"}],
        [],
    )
    assert edits("settings: {default_graph: lane, default_urgency: null}\n") == (
        [{"default_graph": "lane"}],
        [("default_urgency", None)],
    )
    assert edits("settings: {default_graph: lane}\n", "p1-") == ([], [("default_graph", "lane")])


def test_secret_metadata_and_v3_synthetic_credential_are_not_confused_with_persisted_state():
    fixture = document("""secrets: [{name: held, value: secret-one}, {name: gone, value: secret-two}]
forges: [{slug: mock, kind: github, api_base: http://localhost}]
credentials: [{slug: legacy, forge: mock, binding: github.token, secret: held}]
""")
    config = {
        "forges": [{"slug": "mock", "kind": "github", "api_base": "http://localhost"}],
        "credentials": [{"slug": "legacy", "forge": "mock", "binding": "github.token", "secret": "held"}],
    }
    state = snapshot(config, secrets=frozenset({"held"}), ledger=frozenset({("secret", "gone")}))
    result = plan([fixture], state)
    assert {(i.kind, i.key): i.action for i in result.intentions} == {
        ("forge", "mock"): "adopt",
        ("secret", "held"): "adopt",
        ("secret", "gone"): "create",
        ("credential", "legacy"): "create",
    }
    assert "secret-one" not in repr(result) and "secret-two" not in repr(result)
    assert result.differences == ()


@pytest.mark.parametrize(
    ("body", "kind", "key"),
    [
        ("credentials: [{slug: c, forge: missing, binding: github.token, secret: s}]\n", "forge", "missing"),
        ("projects: [{slug: p, sources: [missing]}]\n", "source", "missing"),
        ("urgency_order: [missing]\n", "urgency", "missing"),
        ("settings: {default_urgency: missing}\n", "urgency", "missing"),
    ],
)
def test_unresolved_references_refuse_with_source_location(body: str, kind: str, key: str):
    with pytest.raises(ApplicationRefusal, match=rf"shell\.yaml:17: unresolved {kind} reference {key}"):
        plan([document(body)], snapshot())


def test_stale_ledger_key_does_not_resolve_reference():
    with pytest.raises(ApplicationRefusal, match="unresolved source reference vanished"):
        plan(
            [document("projects: [{slug: p, sources: [vanished]}]\n")],
            snapshot(ledger=frozenset({("source", "vanished")})),
        )


def test_prefixed_settings_are_compared_not_sent_and_omitted_nested_fields_stay_omitted():
    fixture = document("""urgencies: [{slug: high}]
settings: {default_urgency: high}
projects: [{slug: p, sources: []}]
""")
    state = snapshot({"settings": {"default_urgency": "standard"}})
    result = plan([fixture], state, "p1-")
    assert [(d.field, d.env, d.fixture) for d in result.differences] == [("default_urgency", "standard", "p1-high")]
    assert not any(i.kind == "settings" for i in result.intentions)
    project = next(i for i in result.intentions if i.kind == "project")
    assert project.value == {"slug": "p1-p", "sources": []}


def test_settings_explicit_null_is_a_difference_not_an_omission():
    state = snapshot({"settings": {"default_urgency": "standard"}})
    assert not plan([document("")], state).differences
    result = plan([document("settings: null\n")], state)
    assert [(d.field, d.env, d.fixture) for d in result.differences] == [
        ("settings", {"default_urgency": "standard"}, None)
    ]
