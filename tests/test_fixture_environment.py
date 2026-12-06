from pathlib import Path

import pytest

from blizzard_mock.mock_data.internal.fixture_environment import (
    EnvironmentRefusal,
    environment_from_values,
    resolve_environment,
)


@pytest.fixture
def values(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "feature" / ".winter" / "state"
    return {
        "WINTER_ENV": "feature",
        "BZ_HUB_PORT": "12345",
        "BZ_FORGE_PORT": "12346",
        "BZ_HUB_URL": "http://127.0.0.1:12345",
        "BZ_HUB_RUNTIME": str(state / "hub"),
        "BZ_RUNNER_RUNTIME": str(state / "runner"),
        "CUSTOM": "winter value",
    }


def test_resolves_values_without_creating_runtime(tmp_path: Path, values: dict[str, str]) -> None:
    target = environment_from_values("feature", tmp_path, values)
    assert target.forge_url == "http://127.0.0.1:12346"
    assert target.variables["CUSTOM"] == "winter value"
    assert not target.hub_runtime.exists()
    target.validate_forge_url("http://localhost:12346/api")


@pytest.mark.parametrize(
    "url",
    ["https://127.0.0.1:12345", "http://example.com:12345", "http://127.0.0.1:9999", "http://x@127.0.0.1:12345"],
)
def test_refuses_unsafe_hub(tmp_path: Path, values: dict[str, str], url: str) -> None:
    values["BZ_HUB_URL"] = url
    with pytest.raises(EnvironmentRefusal, match="hub"):
        environment_from_values("feature", tmp_path, values)


def test_forges_are_fenced(tmp_path: Path, values: dict[str, str]) -> None:
    target = environment_from_values("feature", tmp_path, values)
    with pytest.raises(EnvironmentRefusal, match="forge"):
        target.validate_forge_url("http://127.0.0.1:12345")


@pytest.mark.parametrize("link", ["runtime", "data", "ledger"])
def test_refuses_symlink_escape(tmp_path: Path, values: dict[str, str], link: str) -> None:
    runtime = Path(values["BZ_HUB_RUNTIME"])
    outside = tmp_path / "outside"
    outside.mkdir()
    runtime.parent.mkdir(parents=True)
    if link == "runtime":
        runtime.symlink_to(outside)
    else:
        runtime.mkdir()
        (runtime / ("data" if link == "data" else "fixtures")).symlink_to(outside)
    with pytest.raises(EnvironmentRefusal):
        environment_from_values("feature", tmp_path, values)


@pytest.mark.parametrize("url", ["sqlite:////etc/other.db", "postgresql://localhost/db", "sqlite:///:memory:"])
def test_refuses_external_stores(tmp_path: Path, values: dict[str, str], url: str) -> None:
    runtime = Path(values["BZ_HUB_RUNTIME"])
    runtime.mkdir(parents=True)
    (runtime / "blizzard-hub.toml").write_text(f'db_url = "{url}"\n')
    with pytest.raises(EnvironmentRefusal, match="store"):
        environment_from_values("feature", tmp_path, values)


def test_winter_output_is_only_substitution_source(
    tmp_path: Path, values: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "winter"
    output = "\n".join(f"export {key}='{value}'" for key, value in values.items())
    binary.write_text(f"#!/bin/sh\nprintf '%s\\n' \"{output}\"\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AMBIENT_ONLY", "secret")
    target = resolve_environment("feature", tmp_path)
    assert "AMBIENT_ONLY" not in target.variables


def test_runner_url_is_fenced_to_the_environments_runner_port(tmp_path: Path, values: dict[str, str]) -> None:
    values["BZ_RUNNER_PORT"] = "12347"
    target = environment_from_values("feature", tmp_path, values)
    target.validate_runner_url("http://127.0.0.1:12347")
    with pytest.raises(EnvironmentRefusal, match="runner"):
        target.validate_runner_url("http://127.0.0.1:12346")


def test_runner_url_is_refused_without_a_runner_port(tmp_path: Path, values: dict[str, str]) -> None:
    target = environment_from_values("feature", tmp_path, values)
    with pytest.raises(EnvironmentRefusal, match="runner port"):
        target.validate_runner_url("http://127.0.0.1:12347")
