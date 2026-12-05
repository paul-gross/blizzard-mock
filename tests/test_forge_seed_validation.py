"""Seed validation refuses unsafe requests before touching real origins."""

import tempfile
from pathlib import Path

import pytest

from tests.forge_world import forge


def _repo() -> dict[str, object]:
    return {
        "owner": "fixture",
        "name": "safe",
        "default_branch": "main",
        "history": [{"message": "first", "author": "alice", "at": "2026-01-01T00:00:00Z", "files": {"a": "one"}}],
    }


def _tree(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}


@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("owner", "../escape"),
        ("owner", "/absolute"),
        ("name", ".."),
        ("name", "."),
        ("name", "../escape"),
        ("name", "nested/repo"),
        ("name", "/absolute"),
    ],
)
def test_invalid_repository_names_refused_in_check_and_apply(
    tmp_path: Path, field: str, value: str, check: bool
) -> None:
    body = _repo()
    body[field] = value
    with forge(tmp_path) as client:
        before = _tree(tmp_path)
        response = client.post("/_seed/repos", json={**body, "check": check})
        assert response.status_code == 422, response.text
        assert _tree(tmp_path) == before


@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize("path", [".git/config", "dir/.git/config", "../escape", "dir/../../escape", "absolute"])
def test_unsafe_history_paths_refused_in_check_and_apply(
    tmp_path: Path, path: str, check: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    if path == "absolute":
        path = str(tmp_path / "escape")
    body = _repo()
    body["history"] = [{"message": "first", "author": "alice", "at": "2026-01-01T00:00:00Z", "files": {path: "bad"}}]
    with forge(tmp_path) as client:
        before = _tree(tmp_path)
        response = client.post("/_seed/repos", json={**body, "check": check})
        assert response.status_code == 422, response.text
        assert _tree(tmp_path) == before
        assert not (tmp_path / "repos/fixture/safe.git").exists()


@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize("branch", ["", "../escape", "-bad", "has space", "a..b", "a.lock", "main~1"])
def test_invalid_default_branch_refused_in_check_and_apply(tmp_path: Path, branch: str, check: bool) -> None:
    body = _repo()
    body["default_branch"] = branch
    with forge(tmp_path) as client:
        before = _tree(tmp_path)
        response = client.post("/_seed/repos", json={**body, "check": check})
        assert response.status_code == 422, response.text
        assert _tree(tmp_path) == before


@pytest.mark.parametrize("check", [True, False])
def test_naive_history_timestamp_refused_in_check_and_apply(tmp_path: Path, check: bool) -> None:
    body = _repo()
    body["history"] = [{"message": "first", "author": "alice", "at": "2026-01-01T00:00:00", "files": {"a": "one"}}]
    with forge(tmp_path) as client:
        before = _tree(tmp_path)
        response = client.post("/_seed/repos", json={**body, "check": check})
        assert response.status_code == 422, response.text
        assert _tree(tmp_path) == before
