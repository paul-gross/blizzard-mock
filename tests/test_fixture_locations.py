"""Fixture field diagnostics point to the original YAML, not model defaults."""

import pytest

from blizzard_mock.mock_data.internal.fixture_loader import FixtureRefusal, parse_fixture
from blizzard_mock.mock_data.internal.fixture_locations import fixture_locations


def test_locations_include_nested_fields_and_fall_back_to_authored_parent() -> None:
    locations = fixture_locations(
        "kind: shell\nwork_sources:\n  - slug: toy\n    locator: org/toy\n",
        "shell.yaml",
    )
    assert locations.at("work_sources", 0, "locator") == "shell.yaml:4"
    assert locations.at("work_sources", 0, "missing") == "shell.yaml:3"
    assert locations.at("absent") == "shell.yaml:1"


def test_locations_do_not_retain_scalar_values_and_handle_recursive_aliases() -> None:
    locations = fixture_locations("secret: &s\n  value: private\n  recursive: *s\n", "shell.yaml")
    assert locations.at("secret", "recursive") == "shell.yaml:3"
    assert "private" not in repr(locations)


def test_malformed_yaml_diagnostic_does_not_echo_secret() -> None:
    with pytest.raises(FixtureRefusal) as error:
        parse_fixture("secrets: [{name: token, value: private-secret\n", "shell.yaml", {})
    assert "shell.yaml:" in str(error.value)
    assert "private-secret" not in str(error.value)
