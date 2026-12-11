from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx2 as httpx
import pytest

from tests.support import fixture_apply_environment
from tests.support.fixture_apply_environment import Daemon, FixtureApplyEnvironment, lay_hub_store


def test_forge_publishes_a_healthy_ephemeral_address_and_stops(tmp_path: Path) -> None:
    origins = tmp_path / "origins"
    origins.mkdir()
    daemon = Daemon(
        [sys.executable, "-m", "blizzard_mock.forge.cli", "--repos-dir", str(origins)],
        tmp_path,
        "forge",
        "/healthz",
    )
    try:
        assert httpx.get(daemon.url + "/healthz").status_code == 200
        assert daemon.url != "http://127.0.0.1:0"
    finally:
        daemon.close()
    assert daemon.process.poll() is not None


def test_failed_daemon_start_is_bounded_and_reaped(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="exited during startup"):
        Daemon([sys.executable, "-c", "raise SystemExit(1)"], tmp_path, "failed", "/healthz", timeout=5)


def _counting_hub(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "inits.log"
    binary = tmp_path / "hub"
    binary.write_text(f'#!/bin/sh\necho "$2" >> {log}\nmkdir -p "$2"\necho seed > "$2/hub.db"\n')
    binary.chmod(0o755)
    return binary, log


def test_hub_store_is_initialized_once_per_process_and_copied_per_environment(tmp_path: Path) -> None:
    binary, log = _counting_hub(tmp_path)
    first, second = tmp_path / "a" / "hub", tmp_path / "b" / "hub"
    lay_hub_store(binary, first)
    lay_hub_store(binary, second)
    assert len(log.read_text().splitlines()) == 1
    (first / "hub.db").write_text("written through the first hub\n")
    assert (second / "hub.db").read_text() == "seed\n"
    assert (fixture_apply_environment.hub_template(binary) / "hub.db").read_text() == "seed\n"


def test_hub_template_is_removed_when_the_process_ends(tmp_path: Path) -> None:
    binary, _ = _counting_hub(tmp_path)
    code = (
        "import sys; from pathlib import Path\n"
        "from tests.support.fixture_apply_environment import hub_template\n"
        "print(hub_template(Path(sys.argv[1])))\n"
    )
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(
        [sys.executable, "-c", code, str(binary)], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out and not Path(out).exists()


@pytest.mark.e2e
@pytest.mark.needs_blizzard
def test_fixture_mints_and_provisions_before_hosting_real_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_PYTHON", "3.12")
    mock = Path(__file__).resolve().parents[1]
    workspace = Path(os.environ.get("BLIZZARD_MOCK_WINTER_SOURCE", str(mock.parents[1])))
    assert (workspace / "tools/winter-cli/pyproject.toml").is_file()
    assert (workspace / ".winter/ext/service-process-compose/winter-ext.toml").is_file()
    subprocess.run(["git", "-C", str(workspace), "rev-parse", "--verify", "HEAD^{commit}"], check=True)
    with (
        tempfile.TemporaryDirectory(prefix="f", dir=os.environ.get("BLIZZARD_TMPDIR")) as directory,
        FixtureApplyEnvironment(
            Path(directory) / "e",
            workspace,
            mock.parent / "blizzard" / ".venv" / "bin" / "blizzard-hub",
            mock / ".venv" / "bin" / "blizzard-mock-forge",
        ) as fixture,
    ):
        assert "UV_PYTHON" not in fixture.env
        assert (fixture.layout.workspace / "work" / "toy-api").is_dir()
        assert httpx.get(fixture.env["BZ_HUB_URL"] + "/api/health", trust_env=False).status_code == 200
        assert httpx.get(fixture.env["BZ_FORGE_URL"] + "/repos/blizzard/toy-api", trust_env=False).status_code == 200
        resolved = fixture.winter("env", "work", "--resolve")
        assert fixture.env["BZ_HUB_URL"] in resolved
        assert fixture.env["BZ_FORGE_URL"] in resolved
        fixture.winter("service", "up", "work/forge", "work/hub", "--wait", "--timeout", "30")
        document = fixture.scratch / "shell.yaml"
        document.write_text("fixture: 1\nkind: shell\nname: smoke\n")
        ledger = Path(fixture.env["BZ_HUB_RUNTIME"]) / "fixtures" / "ledger.db"
        assert not ledger.exists()
        assert not Path(fixture.env["BZ_RUNNER_RUNTIME"]).exists()
        check = subprocess.run(
            [str(mock / ".venv/bin/blizzard-mock-data"), "fixture", "check", str(document), "--env", "work"],
            cwd=fixture.layout.workspace,
            env=fixture.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert check.returncode == 0, check.stderr
        assert not ledger.exists()
        runner_url = fixture.start_runner()
        hub_url = fixture.env["BZ_HUB_URL"]
        forge_url = fixture.env["BZ_FORGE_URL"]
        assert httpx.get(runner_url + "/api/health", trust_env=False).status_code == 200
    for url in (hub_url, forge_url, runner_url):
        with pytest.raises(httpx.ConnectError):
            httpx.get(url + "/healthz", timeout=1, trust_env=False)
