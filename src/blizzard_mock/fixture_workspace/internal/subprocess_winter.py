"""Run the real winter CLI against a fixture — the ``IWinterCli`` adapter.

Invokes the fixture's own ``tools/winter-cli`` via ``uv run``, CWD
pinned there so winter's root-walk resolves the fixture rather than the outer
workspace (pinned by ``tests/test_pin_mock.py``).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import structlog

from blizzard_mock.fixture_workspace.errors import FixtureError

log = structlog.get_logger(__name__)


def winter_env() -> dict[str, str]:
    """Let uv select an interpreter compatible with the fixture's winter project."""
    return {key: value for key, value in os.environ.items() if key != "UV_PYTHON"}


class SubprocessWinterCli:
    """``IWinterCli`` over the fixture's own ``tools/winter-cli`` (uv)."""

    def run(self, workspace: Path, args: Sequence[str]) -> None:
        cli = self._cli_dir(workspace)
        cmd = ["uv", "run", "--project", str(cli), "winter", *args]
        self._run(cmd, cwd=cli, what=f"winter {' '.join(args)}")
        log.info("fixture.winter.run", workspace=str(workspace), args=list(args))

    @staticmethod
    def _cli_dir(workspace: Path) -> Path:
        cli = workspace / "tools" / "winter-cli"
        if not cli.is_dir():
            raise FixtureError(f"no tools/winter-cli under fixture workspace {workspace}")
        return cli

    @staticmethod
    def _run(cmd: list[str], *, cwd: Path, what: str) -> None:
        result = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=winter_env(),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            tail = (result.stderr or result.stdout).strip()[-2000:]
            raise FixtureError(f"{what} failed ({result.returncode}): {tail}")
