"""The checkout fixture library is accepted by both authoring contracts."""

import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from blizzard_mock.mock_data.internal.fixture_loader import load_fixture

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
VARIABLES = {"BZ_FORGE_PORT": "12345", "BZ_BASE_BRANCH": "main"}
EXPECTED = {
    "env/shell.yaml",
    "scale/activity.yaml",
    "scale/backlog.yaml",
    "scale/shell.yaml",
    "starter/activity.yaml",
    "starter/backlog-billing.yaml",
    "starter/backlog.yaml",
    "starter/codebase-billing.yaml",
    "starter/gardening.yaml",
    "starter/graphs.yaml",
    "starter/runners.yaml",
    "starter/shell.yaml",
}


def test_fixture_library() -> None:
    paths = sorted(ROOT.rglob("*.yaml"))
    assert {str(path.relative_to(ROOT)) for path in paths} >= EXPECTED
    schema = json.loads((ROOT / "schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for path in paths:
        load_fixture(path, VARIABLES)
        text = path.read_text()
        for name, value in VARIABLES.items():
            text = text.replace("${" + name + "}", value)
        validator.validate(yaml.safe_load(text))  # pyright: ignore[reportUnknownMemberType]  # PyYAML lacks complete types.
