from datetime import date
from pathlib import Path

import pytest
import yaml
from yaml.nodes import Node

from blizzard_mock.mock_data.domain.fixture.ordering import order_fixtures
from blizzard_mock.mock_data.internal.fixture_loader import FixtureRefusal, load_fixture, parse_fixture


def test_explicit_substitution_and_no_recursive_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VALUE", "ambient")
    fixture = parse_fixture("fixture: 1\nkind: shell\nname: ${VALUE}\n", "one.yaml", {"VALUE": "${OTHER}"})
    assert fixture.name == "${OTHER}"
    with pytest.raises(FixtureRefusal, match=r"one.yaml:3: unset variable VALUE"):
        parse_fixture("fixture: 1\nkind: shell\nname: ${VALUE}\n", "one.yaml", {})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("fixture: 1\nkind: shell\nname: [\n", r"broken.yaml:4:"),
        ("fixture: 1\nkind: nope\nname: test\n", r"broken.yaml:2:"),
        ("fixture: 1\nname: test\n", r"broken.yaml:1:"),
        ("fixture: 1\nkind: shell\nname: test\nissues: []\n", r"broken.yaml:4:.*kind backlog"),
        (
            "fixture: 1\nkind: runners\nname: test\nhosts:\n  - key: Bad\n    name: x\n    presence: online\n",
            r"broken.yaml:5:",
        ),
    ],
)
def test_refusals_have_source_lines(text: str, message: str) -> None:
    with pytest.raises(FixtureRefusal, match=message):
        parse_fixture(text, "broken.yaml", {})


@pytest.mark.parametrize(
    "scalar",
    [
        "2026-99-99",
        "2026-02-30",
        "2026-01-01T25:00:00Z",
        "!!int nope",
        '!!int ""',
        '!!int "+"',
        '!!float ""',
        '!!float "-"',
        "!!bool maybe",
        "!!timestamp foo",
        "!!binary 'a'",
    ],
)
def test_invalid_nested_scalar_reports_file_and_line(tmp_path: Path, scalar: str) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text(
        f"fixture: 1\nkind: graphs\nname: test\ngraphs:\n  - definition:\n      name: example\n      at: {scalar}\n"
    )
    with pytest.raises(FixtureRefusal) as exc:
        load_fixture(path, {})
    assert str(exc.value).startswith(f"{path}:7:")


def test_valid_yaml_date_preserves_date_type() -> None:
    fixture = parse_fixture(
        "fixture: 1\nkind: graphs\nname: test\ngraphs:\n  - definition:\n      name: example\n      at: 2026-01-02\n",
        "valid.yaml",
        {},
    )
    assert fixture.kind == "graphs"
    assert fixture.graphs[0].definition["at"] == date(2026, 1, 2)


@pytest.mark.parametrize(
    ("scalar", "expected"),
    [('!!int "42"', 42), ('!!float "1.5"', 1.5), ("!!bool true", True), ("!!timestamp 2026-01-02", date(2026, 1, 2))],
)
def test_valid_explicit_scalar(scalar: str, expected: object) -> None:
    fixture = parse_fixture(
        f"fixture: 1\nkind: graphs\nname: test\ngraphs:\n  - definition:\n      name: example\n      at: {scalar}\n",
        "valid.yaml",
        {},
    )
    assert fixture.kind == "graphs"
    result = fixture.graphs[0].definition["at"]
    assert result == expected
    assert type(result) is type(expected)


def test_unrelated_constructor_error_is_not_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_constructor(self: yaml.SafeLoader, node: Node, deep: bool = False) -> object:
        raise ValueError("programmer error")

    monkeypatch.setattr(yaml.SafeLoader, "construct_object", broken_constructor)
    with pytest.raises(ValueError, match="programmer error") as exc:
        parse_fixture("fixture: 1\n", "fixture.yaml", {})
    assert not isinstance(exc.value, FixtureRefusal)


def test_kind_order_not_filename_order(tmp_path: Path) -> None:
    paths: list[Path] = []
    kinds = ["activity", "runners", "gardening", "graphs", "backlog", "codebase", "shell"]
    for index, kind in enumerate(kinds):
        path = tmp_path / f"{index}.yaml"
        required = "repo: {owner: x, name: x, default_branch: main}\nhistory: []\n" if kind == "codebase" else ""
        path.write_text(f"fixture: 1\nkind: {kind}\nname: {kind}\n{required}")
        paths.append(path)
    fixtures = [load_fixture(path, {}) for path in paths]
    assert [fixture.kind for fixture in order_fixtures(fixtures)] == list(reversed(kinds))
