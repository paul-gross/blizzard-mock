"""Lease-private workspace and daemon primitives for fixture apply checks."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx

from blizzard_mock.fixture_workspace.internal.subprocess_git import SubprocessGit
from blizzard_mock.fixture_workspace.internal.subprocess_winter import SubprocessWinterCli
from blizzard_mock.fixture_workspace.scratch import FixtureLayout
from blizzard_mock.fixture_workspace.service import FixtureWorkspaceService


def persistence_failure_driver(boundary: str, store: str | None = None) -> str:
    """CLI entrypoint with a test-only collaborator injected before composition. ``store`` limits the failure to the
    batch of that store, ``hub`` or ``runner``; unnamed, the first batch fails."""
    assert boundary in {"after_pending", "after_store_commit"}
    assert store in {None, "hub", "runner"}
    return f"""
from blizzard_mock.mock_data.internal import fixture_persistence
original = fixture_persistence.write_fixture_batch
def fail():
    raise ValueError("injected persistence failure: {boundary}")
def injected(runtime, target, batch, **kwargs):
    found = "runner" if batch.entries[0].store == "runner" else "hub"
    if {store!r} in (None, found):
        kwargs[{boundary!r}] = fail
    return original(runtime, target, batch, **kwargs)
fixture_persistence.write_fixture_batch = injected
from blizzard_mock.mock_data.cli import cli
cli()
"""


def failing_forge(writes: int) -> str:
    """CLI entrypoint whose forge lets ``writes`` seed batch writes through and fails the apply at the next one.

    Checks always pass through, so the apply plans in full and stops with exit 4 after its ``writes``-th write.
    """
    return f"""
from blizzard_mock.mock_data.internal import fixture_forge
original = fixture_forge.FixtureForge.seed_batch
written = 0
def seed_batch(self, items, *, check):
    global written
    if not check and written >= {writes}:
        raise fixture_forge.ForgeRefusal("injected forge failure after {writes} writes")
    results = original(self, items, check=check)
    if not check:
        written += 1
    return results
fixture_forge.FixtureForge.seed_batch = seed_batch
from blizzard_mock.mock_data.cli import cli
cli()
"""


def write_observation_driver(output: Path) -> str:
    """Run the CLI while recording executed SQLAlchemy and sqlite3 DML statements."""
    return f"""
import sqlite3
from sqlalchemy import event
from sqlalchemy.engine import Engine

def observe(statement):
    if statement.lstrip().split(None, 1)[0].upper() in {{"INSERT", "UPDATE", "DELETE", "REPLACE"}}:
        with open({str(output)!r}, "a", encoding="utf-8") as out:
            out.write(statement.replace("\\n", " ") + "\\n")

@event.listens_for(Engine, "before_cursor_execute")
def sqlalchemy_statement(conn, cursor, statement, parameters, context, executemany):
    observe(statement)

connect = sqlite3.connect
def traced_connect(*args, **kwargs):
    connection = connect(*args, **kwargs)
    connection.set_trace_callback(observe)
    return connection
sqlite3.connect = traced_connect

from blizzard_mock.mock_data.cli import cli
cli()
"""


def _clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("BZ_") and not key.lower().endswith("_proxy")
    }


def _winter_clean_env() -> dict[str, str]:
    env = _clean_env()
    env.pop("UV_PYTHON", None)
    return env


@contextmanager
def provisioned_target(mock: Path, prefix: str = "fixture-apply-") -> Generator[FixtureApplyEnvironment]:
    """A fixture apply environment over the sibling blizzard's hub and this checkout's forge, torn down after use."""
    winter = Path(os.environ.get("BLIZZARD_MOCK_WINTER_SOURCE", str(mock.parents[1])))
    assert (winter / "tools/winter-cli/pyproject.toml").is_file()
    # A runner's unix socket path is short, so a target that hosts one passes a short ``prefix``.
    with (
        tempfile.TemporaryDirectory(prefix=prefix, dir=os.environ.get("BLIZZARD_TMPDIR")) as directory,
        FixtureApplyEnvironment(
            Path(directory) / "e",
            winter,
            mock.parent / "blizzard/.venv/bin/blizzard-hub",
            mock / ".venv/bin/blizzard-mock-forge",
        ) as environment,
    ):
        yield environment


class Daemon:
    """A child daemon whose bound address and health are published before use."""

    def __init__(self, command: list[str], root: Path, name: str, health: str, *, timeout: float = 30) -> None:
        self.log = root / f"{name}.log"
        listening = root / f"{name}.listening"
        listening.unlink(missing_ok=True)
        with self.log.open("w") as output:
            self.process = subprocess.Popen(
                [*command, "--host", "127.0.0.1", "--port", "0", "--listening-file", str(listening)],
                cwd=root,
                env={**_clean_env(), "HOME": str(root), "XDG_CONFIG_HOME": str(root / "config")},
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError(f"{name} exited during startup: {self.log.read_text()}")
                if listening.exists():
                    url = listening.read_text().strip()
                    try:
                        if httpx.get(url + health, timeout=0.5, trust_env=False).status_code == 200:
                            self.url = url
                            return
                    except httpx.HTTPError:
                        pass
                time.sleep(0.1)
            raise TimeoutError(f"{name} did not become healthy: {self.log.read_text()}")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


class FixtureApplyEnvironment:
    """A provisioned fixture workspace with a real hub and forge."""

    def __init__(self, scratch: Path, winter_source: Path, hub_binary: Path, forge_binary: Path) -> None:
        self.scratch = scratch
        self.winter_source = winter_source
        self.hub_binary = hub_binary
        self.forge_binary = forge_binary
        self.stack = ExitStack()

    def __enter__(self) -> FixtureApplyEnvironment:
        self.scratch.mkdir(parents=True, exist_ok=False)
        try:
            winter = SubprocessWinterCli()
            service = FixtureWorkspaceService(
                git=SubprocessGit(), winter=winter, scratch_root=self.scratch, winter_source=self.winter_source
            )
            self.layout: FixtureLayout = service.mint("f")
            self._configure_services()
            self._winter(["ws", "init"])
            winter.run(self.layout.workspace, ["ws", "init", "work"])
            winter.run(self.layout.workspace, ["provision", "work"])
            hub_dir = self.layout.workspace / "work" / ".winter" / "state" / "hub"
            subprocess.run([str(self.hub_binary), "init", str(hub_dir)], cwd=self.scratch, env=_clean_env(), check=True)
            self.stack.callback(self._stop_services)
            self._winter(["service", "up", "work/forge", "work/hub", "--wait", "--timeout", "30"])
            hub_url = (self.scratch / "hub.listening").read_text().strip()
            forge_url = (self.scratch / "forge.listening").read_text().strip()
            self.env = {
                **_winter_clean_env(),
                "PATH": f"{self.layout.workspace / 'tools/winter-cli/bin'}:{os.environ.get('PATH', '')}",
                "XDG_RUNTIME_DIR": os.environ.get("BLIZZARD_TMPDIR", tempfile.gettempdir()),
                "BZ_HUB_URL": hub_url,
                "BZ_FORGE_URL": forge_url,
                "BZ_FORGE_REPOS_DIR": str(self.layout.origins),
                "BZ_HUB_RUNTIME": str(hub_dir),
                "BZ_RUNNER_RUNTIME": str(hub_dir.parent / "runner"),
                "BZ_BASE_BRANCH": "main",
            }
            self._publish()
            return self
        except BaseException as exc:
            try:
                self.stack.close()
            except Exception as cleanup:
                exc.add_note(f"service teardown failed: {cleanup}")
            raise

    def __exit__(self, *args: object) -> None:
        try:
            self.stack.close()
        except Exception as cleanup:
            if isinstance(args[1], BaseException):
                args[1].add_note(f"service teardown failed: {cleanup}")
            else:
                raise

    def start_runner(self) -> str:
        """A stepped runner joined to the hub, whose workers are the mock harness."""
        runner = self.hub_binary.with_name("blizzard-runner")
        runner_dir = Path(self.env["BZ_RUNNER_RUNTIME"])
        subprocess.run(
            [str(runner), "init", str(runner_dir), "--hub", self.env["BZ_HUB_URL"]],
            cwd=self.scratch,
            env={
                **_clean_env(),
                "HOME": str(self.scratch),
                "XDG_CONFIG_HOME": str(self.scratch / "config"),
                "BZ_HARNESS_BINARY": str(self.forge_binary.with_name("mock-claude-code")),
                "BZ_TRANSCRIPTS_ROOT": self.env["BZ_TRANSCRIPTS_ROOT"],
            },
            check=True,
            timeout=60,
        )
        host_file = runner_dir / "blizzard-host.toml"
        host_file.write_text(host_file.read_text().replace('provider = "anthropic"', 'provider = "none"'))
        daemon = Daemon(
            [str(runner), "host", "--dir", str(runner_dir), "--loop", "stepped"],
            self.scratch,
            "runner",
            "/api/health",
        )
        self.stack.callback(daemon.close)
        return daemon.url

    def winter(self, *args: str) -> str:
        cli = self.layout.workspace / "tools" / "winter-cli"
        env = {**_winter_clean_env(), "XDG_RUNTIME_DIR": os.environ.get("BLIZZARD_TMPDIR", tempfile.gettempdir())}
        result = subprocess.run(
            ["uv", "run", "--project", str(cli), "winter", *args],
            cwd=cli,
            env=env,
            check=True,
            timeout=90,
            capture_output=True,
            text=True,
        )
        return result.stdout

    @contextmanager
    def failing_hub(self, path: str, *, after_effect: bool = False) -> Generator[list[tuple[str, str, str | None]]]:
        """Publish a loopback relay that fails one write, optionally after forwarding it."""
        upstream = self.env["BZ_HUB_URL"]
        requests: list[tuple[str, str, str | None]] = []
        failed = False

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self) -> None:
                nonlocal failed
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                requests.append((self.command, self.path, self.headers.get("X-Blizzard-Tenant")))
                inject = self.command == "POST" and self.path == path and not failed
                if inject:
                    failed = True
                if inject and not after_effect:
                    status, content, content_type = 503, b'{"detail":"injected failure"}', "application/json"
                else:
                    headers = {k: v for k, v in self.headers.items() if k.lower() not in {"host", "content-length"}}
                    response = httpx.request(
                        self.command, upstream + self.path, content=body, headers=headers, trust_env=False, timeout=30
                    )
                    status, content = response.status_code, response.content
                    content_type = response.headers.get("content-type", "application/json")
                    if inject:
                        status, content, content_type = 503, b'{"detail":"injected failure"}', "application/json"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = handle_request
            do_POST = handle_request

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        config = self.layout.workspace / ".winter" / "config.toml"
        original = config.read_text()
        relay = f"http://127.0.0.1:{server.server_port}"
        updated = original.replace(json.dumps(upstream), json.dumps(relay))
        updated = updated.replace(
            f"BZ_HUB_PORT = {json.dumps(self.env['BZ_HUB_PORT'])}",
            f"BZ_HUB_PORT = {json.dumps(str(server.server_port))}",
        )
        thread.start()
        try:
            config.write_text(updated)
            yield requests
        finally:
            config.write_text(original)
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def _winter(self, args: list[str]) -> None:
        self.winter(*args)

    def _stop_services(self) -> None:
        try:
            self._winter(["service", "down", "work"])
        finally:
            self._winter(["service", "down", "workspace"])

    def _configure_services(self) -> None:
        config = self.layout.workspace / ".winter" / "config.toml"
        extension = self.winter_source / ".winter" / "ext" / "service-process-compose"
        with config.open("a") as out:
            out.write(
                '\n[capabilities]\nservice = "winter-service-process-compose"\n'
                '\n[[standalone_repository]]\nname = "winter-service-process-compose"\n'
                f'url = {json.dumps(extension.as_uri())}\npath = ".winter/ext/service-process-compose"\n'
            )
        manifest = self.layout.workspace / ".winter/config/winter-service-process-compose/config.toml"
        manifest.parent.mkdir(parents=True, exist_ok=True)

        def entry(name: str, command: list[str], endpoint: str) -> str:
            listening = self.scratch / f"{name}.listening"
            listening.unlink(missing_ok=True)
            cmd = shlex.join(
                [
                    "env",
                    "-u",
                    "BZ_FORGE_URL",
                    "-u",
                    "BZ_FORGE_REPOS_DIR",
                    *command,
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--listening-file",
                    str(listening),
                ]
            )
            health = f'test -s {shlex.quote(str(listening))} && curl --noproxy "*" -fsS "$(cat {shlex.quote(str(listening))}){endpoint}" >/dev/null'
            return (
                f'\n[[service]]\nname = "{name}"\ncmd = {json.dumps(cmd)}\n'
                f'[service.health]\ntype = "cmd"\ntarget = {json.dumps(health)}\n'
            )

        manifest.write_text(
            entry("forge", [str(self.forge_binary), "--repos-dir", str(self.layout.origins)], "/healthz")
            + entry(
                "hub",
                [
                    str(self.hub_binary),
                    "host",
                    "--dir",
                    str(self.layout.workspace / "work" / ".winter" / "state" / "hub"),
                ],
                "/api/health",
            )
        )

    def _publish(self) -> None:
        config = self.layout.workspace / ".winter" / "config.toml"
        self.env["BZ_HUB_PORT"] = str(urlsplit(self.env["BZ_HUB_URL"]).port)
        self.env["BZ_FORGE_PORT"] = str(urlsplit(self.env["BZ_FORGE_URL"]).port)
        self.env["BZ_WORKSPACE_ROOT"] = str(self.layout.workspace)
        self.env["BLIZZARD_MOCK_SCRATCH_ROOT"] = str(self.scratch / "t")
        self.env["BZ_TRANSCRIPTS_ROOT"] = str(self.scratch / "t" / "work" / "transcripts")
        with config.open("a") as out:
            out.write("\n[env.feature.vars]\n")
            for name in (
                "BZ_HUB_URL",
                "BZ_FORGE_URL",
                "BZ_HUB_PORT",
                "BZ_FORGE_PORT",
                "BZ_FORGE_REPOS_DIR",
                "BZ_WORKSPACE_ROOT",
                "BZ_HUB_RUNTIME",
                "BZ_RUNNER_RUNTIME",
                "BZ_BASE_BRANCH",
                "BLIZZARD_MOCK_SCRATCH_ROOT",
                "BZ_TRANSCRIPTS_ROOT",
            ):
                out.write(f"{name} = {json.dumps(self.env[name])}\n")
