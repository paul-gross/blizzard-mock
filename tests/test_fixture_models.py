"""Fixture authoring models reject invalid records before any writes."""

import json

import pytest
from pydantic import TypeAdapter, ValidationError

from blizzard_mock.mock_data.domain.fixture.models import AnyFixture, Closure, GardeningFixture, Runner, Window
from blizzard_mock.mock_data.domain.fixture.models.filler import UsageSpec
from blizzard_mock.mock_data.domain.fixture.schema import fixture_schema, serialize_schema

adapter: TypeAdapter[AnyFixture] = TypeAdapter(AnyFixture)


@pytest.mark.parametrize("kind", ["shell", "backlog", "graphs", "gardening", "runners", "activity"])
def test_empty_families(kind: str) -> None:
    assert adapter.validate_python({"fixture": 1, "kind": kind, "name": "example"}).kind == kind


def test_codebase_and_extras() -> None:
    repo: dict[str, object] = {"owner": "a", "name": "b", "default_branch": "main"}
    doc: dict[str, object] = {
        "fixture": 1,
        "kind": "codebase",
        "name": "x",
        "repo": repo,
        "history": [],
    }
    assert adapter.validate_python(doc).kind == "codebase"
    repo["unknown"] = 1
    with pytest.raises(ValidationError):
        adapter.validate_python(doc)


@pytest.mark.parametrize(
    ("kind", "wrong_field", "required"),
    [
        ("shell", "issues", {}),
        ("codebase", "events", {"repo": {"owner": "a", "name": "b", "default_branch": "main"}, "history": []}),
        ("backlog", "hosts", {}),
        ("graphs", "routines", {}),
        ("gardening", "forges", {}),
        ("runners", "chunks", {}),
        ("activity", "repositories", {}),
    ],
)
def test_wrong_kind_field_is_forbidden(kind: str, wrong_field: str, required: dict[str, object]) -> None:
    doc: dict[str, object] = {"fixture": 1, "kind": kind, "name": "x", **required, wrong_field: []}
    with pytest.raises(ValidationError) as exc:
        adapter.validate_python(doc)
    assert any(error["type"] == "extra_forbidden" and error["loc"][-1] == wrong_field for error in exc.value.errors())


@pytest.mark.parametrize(
    ("kind", "field", "entry"),
    [
        ("shell", "forges", {"slug": "f", "kind": "github", "api_base": "url", "unexpected": 1}),
        (
            "shell",
            "repositories",
            {
                "slug": "r",
                "forge": "f",
                "owner": "o",
                "repo": "r",
                "base_branch": "main",
                "credential": "c",
                "secret_name": "old",
            },
        ),
        ("shell", "urgencies", {"slug": "u", "icon": {"media_type": "image/png", "data": "abc", "extra": 1}}),
        ("gardening", "cadences", {"slug": "c", "schedule": {"cron": "* * * * *", "zone": "UTC", "extra": 1}}),
        ("gardening", "cadences", {"slug": "c", "chores": [{"key": "k", "routine": "r", "extra": 1}]}),
    ],
)
def test_nested_configuration_forbids_extras(kind: str, field: str, entry: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as exc:
        adapter.validate_python({"fixture": 1, "kind": kind, "name": "x", field: [entry]})
    assert any(error["type"] == "extra_forbidden" for error in exc.value.errors())


@pytest.mark.parametrize("key", ["", "Upper", "-leading", "under_score", "space here", "a.b"])
def test_invalid_key_pattern(key: str) -> None:
    with pytest.raises(ValidationError):
        adapter.validate_python(
            {"fixture": 1, "kind": "activity", "name": "x", "chunks": [{"key": key, "work": ["i"], "status": "ready"}]}
        )


@pytest.mark.parametrize("key", ["a", "123", "a-b", "a-"])
def test_valid_key_pattern(key: str) -> None:
    adapter.validate_python(
        {"fixture": 1, "kind": "activity", "name": "x", "chunks": [{"key": key, "work": ["i"], "status": "ready"}]}
    )


@pytest.mark.parametrize(
    "chunk",
    [
        {"key": "x", "work": ["i"], "status": "running"},
        {"key": "x", "work": [], "status": "ready"},
        {"key": "x", "work": ["i"], "status": "ready", "paused": {"at": "now", "by": "a"}},
        {"key": "x", "work": ["i"], "status": "waiting_on_human", "node": "n", "runner": "r"},
        {
            "key": "x",
            "work": ["i"],
            "status": "waiting_on_human",
            "node": "n",
            "runner": "r",
            "questions": [{"text": "q"}],
            "decision": {},
        },
        {"key": "x", "work": ["i"], "status": "paused"},
        {"key": "x", "work": ["i"], "status": "stopped"},
        {"key": "x", "work": ["i"], "status": "needs_human", "node": "n"},
        {"key": "x", "work": ["i"], "status": "running", "node": "n", "runner": "r", "environments": [""]},
        {"key": "x", "work": ["i"], "status": "ready", "environments": ["e"]},
        {
            "key": "x",
            "work": ["i"],
            "status": "paused",
            "paused": {"at": "now", "by": "a"},
            "questions": [{"text": "q"}],
        },
    ],
)
def test_invalid_chunk(chunk: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        adapter.validate_python({"fixture": 1, "kind": "activity", "name": "x", "chunks": [chunk]})


def test_aliases_and_roster() -> None:
    assert (
        UsageSpec.model_validate({"every": "1h", "for": "7d", "models": ["m"], "cost_per_call": [0, 1]}).model_dump(
            by_alias=True
        )["for"]
        == "7d"
    )
    assert Runner(key="r", name="r", presence="online").subscriptions is None
    assert Runner(key="r", name="r", presence="online", subscriptions=[]).subscriptions == []
    proposal: dict[str, object] = {
        "fixture": 1,
        "kind": "gardening",
        "name": "x",
        "proposals": [{"key": "p", "routine": "r", "class": "c", "at": "now", "title": "t", "body": "b"}],
    }
    parsed = adapter.validate_python(proposal)
    assert isinstance(parsed, GardeningFixture)
    assert parsed.proposals[0].model_dump(by_alias=True)["class"] == "c"


def test_local_constraints() -> None:
    with pytest.raises(ValidationError):
        Closure(kind="accepted", by="a", at="now")
    with pytest.raises(ValidationError):
        Closure(kind="passed", item_outcome="minted", by="a", at="now")
    assert Closure(kind="passed", by="a", at="now").item_outcome is None
    assert Closure(kind="accepted", item_outcome="declined", by="a", at="now").item_outcome == "declined"
    with pytest.raises(ValidationError):
        Window(window="custom", utilization_pct=1, resets_at="now")


def test_schema_is_canonical() -> None:
    assert json.loads(serialize_schema()) == fixture_schema()
    assert serialize_schema() == serialize_schema()
