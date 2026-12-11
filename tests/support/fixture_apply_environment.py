"""Lease-private workspace and daemon primitives for fixture apply checks."""

from __future__ import annotations

import json
import os
import shlex
import shutil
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


_hub_templates: dict[Path, tempfile.TemporaryDirectory[str]] = {}
_hub_templates_lock = threading.Lock()


def hub_template(hub_binary: Path) -> Path:
    """A hub directory initialized by ``hub_binary`` once per process, for environments to copy.

    Every environment's ``init`` yields the same store, so only the first one pays for the migration chain. The
    template lives in a temporary directory removed when the process ends.
    """
    with _hub_templates_lock:
        held = _hub_templates.get(hub_binary)
        if held is None:
            held = tempfile.TemporaryDirectory(prefix="hub-template-", dir=os.environ.get("BLIZZARD_TMPDIR"))
            try:
                template = Path(held.name) / "hub"
                subprocess.run([str(hub_binary), "init", str(template)], cwd=held.name, env=_clean_env(), check=True)
            except BaseException:
                held.cleanup()
                raise
            _hub_templates[hub_binary] = held
        return Path(held.name) / "hub"


def lay_hub_store(hub_binary: Path, hub_dir: Path) -> None:
    """Give ``hub_dir`` its own copy of the initialized hub store."""
    shutil.copytree(hub_template(hub_binary), hub_dir, dirs_exist_ok=True)


@contextmanager
def provisioned_target(
    mock: Path, prefix: str = "fixture-apply-", *, resettable: bool = False
) -> Generator[FixtureApplyEnvironment]:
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
            resettable=resettable,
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
    """A provisioned fixture workspace with a real hub and forge.

    ``resettable`` suits ``reset --env``: service ``work/runner`` re-adds its host on start, over its own origins.
    """

    def __init__(
        self, scratch: Path, winter_source: Path, hub_binary: Path, forge_binary: Path, *, resettable: bool = False
    ) -> None:
        self.resettable = resettable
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
            self.origins = self.layout.origins
            if self.resettable:
                self.fixture: FixtureLayout = FixtureWorkspaceService(
                    git=SubprocessGit(),
                    winter=winter,
                    scratch_root=self.scratch / "t",
                    winter_source=self.winter_source,
                ).mint("work")
                self.origins = self.fixture.origins
            self._configure_services()
            self._winter(["ws", "init"])
            winter.run(self.layout.workspace, ["ws", "init", "work"])
            winter.run(self.layout.workspace, ["provision", "work"])
            hub_dir = self.layout.workspace / "work" / ".winter" / "state" / "hub"
            lay_hub_store(self.hub_binary, hub_dir)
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
                "BZ_FORGE_REPOS_DIR": str(self.origins),
                "BZ_HUB_RUNTIME": str(hub_dir),
                "BZ_RUNNER_RUNTIME": str(hub_dir.parent / "runner"),
                "BZ_BASE_BRANCH": "main",
            }
            if self.resettable:
                self._winter(["service", "up", "work/runner", "--wait", "--timeout", "90"])
                self.env["BZ_RUNNER_PORT"] = str(urlsplit(self.listening("runner")).port)
            self._publish()
            if self.resettable:
                self._raise_offline_cutoff()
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

    def _raise_offline_cutoff(self) -> None:
        """A feature env's hub holds a seeded online runner online for hours; a reset keeps the setting."""
        settings = self.env["BZ_HUB_URL"] + "/api/admin/settings"
        revision = httpx.get(settings, trust_env=False, timeout=30).json()["revision"]
        raised = httpx.patch(
            settings,
            headers={"If-Match": str(revision)},
            json={"set": {"runner_offline_after_seconds": 14400}},
            trust_env=False,
            timeout=30,
        )
        raised.raise_for_status()

    def listening(self, service: str) -> str:
        """The address a winter service of this environment published."""
        return (self.scratch / f"{service}.listening").read_text().strip()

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

        def entry(name: str, command: list[str], endpoint: str, script: Path | None = None) -> str:
            listening = self.scratch / f"{name}.listening"
            listening.unlink(missing_ok=True)
            unset = ["env", "-u", "BZ_FORGE_URL", "-u", "BZ_FORGE_REPOS_DIR"]
            bind = ["--host", "127.0.0.1", "--port", "0", "--listening-file", str(listening)]
            if script is not None:
                cmd = shlex.join([*unset, "sh", str(script)])
            elif self.resettable:
                # A forge restarted without a runtime directory forgets everything seeded into it.
                kept = f"export BZ_FORGE_RUNTIME={shlex.quote(str(self.scratch / 'forge-runtime'))}\n"
                cmd = shlex.join(["sh", str(self._pinned(name, [*unset, *command], kept if name == "forge" else ""))])
            else:
                cmd = shlex.join([*unset, *command, *bind])
            health = f'test -s {shlex.quote(str(listening))} && curl --noproxy "*" -fsS "$(cat {shlex.quote(str(listening))}){endpoint}" >/dev/null'
            return (
                f'\n[[service]]\nname = "{name}"\ncmd = {json.dumps(cmd)}\n'
                f'[service.health]\ntype = "cmd"\ntarget = {json.dumps(health)}\n'
            )

        runner = entry("runner", [], "/api/health", self._runner_script()) if self.resettable else ""
        manifest.write_text(
            entry("forge", [str(self.forge_binary), "--repos-dir", str(self.origins)], "/healthz")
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
            + runner
        )

    def _pinned(self, name: str, command: list[str], preamble: str = "") -> Path:
        """A service script whose first start binds port 0 and whose restart pins the port the former one published."""
        listening = shlex.quote(str(self.scratch / f"{name}.listening"))
        script = self.scratch / f"{name}.sh"
        script.write_text(
            "set -eu\n"
            "port=0\n"
            f"if [ -s {listening} ]; then port=\"$(sed 's/.*://' {listening})\"; fi\n"
            f"rm -f {listening}\n"
            f"{preamble}"
            f'exec {shlex.join(command)} --host 127.0.0.1 --port "$port" --listening-file {listening}\n'
        )
        return script

    def _runner_script(self) -> Path:
        """The workspace's ``runner-host.sh`` for this env: join (again) over the env's fixture workspace, then host."""
        runner = str(self.hub_binary.with_name("blizzard-runner"))
        runtime = self.layout.workspace / "work" / ".winter" / "state" / "runner"
        host_file = shlex.quote(str(runtime / "blizzard-host.toml"))
        exports = {
            "HOME": self.scratch,
            "XDG_CONFIG_HOME": self.scratch / "config",
            "BZ_HARNESS_BINARY": self.forge_binary.with_name("mock-claude-code"),
            "BZ_TRANSCRIPTS_ROOT": self.fixture.root / "transcripts",
        }
        workspace = (
            '\n[[workspace]]\nid = "workspace-local"\n'
            f"root = {json.dumps(str(self.fixture.workspace))}\n"
            'provider = "winter"\nenvs = ["e1"]\nbase_branch = "main"\n'
        )
        preamble = (
            "".join(f"export {name}={shlex.quote(str(value))}\n" for name, value in exports.items())
            + f"rm -f {host_file}\n"
            + shlex.join([runner, "init", "--allow-readd", str(runtime)])
            + f' --hub "$(cat {shlex.quote(str(self.scratch / "hub.listening"))})"\n'
            + f"""sed -i 's/^provider = "anthropic"$/provider = "none"/' {host_file}\n"""
            # The probe of an OpenCode with no service to reach outlasts the stop a restart waits for.
            + f"sed -i '/^\\[runner[.]opencode\\]$/,/^enabled = /s/^enabled = true$/enabled = false/' {host_file}\n"
            + "awk '/^\\[\\[workspace\\]\\]/ {skip = 1; next} skip && /^\\[/ {skip = 0} !skip' "
            + f"{host_file} > {host_file}.tmp\n"
            + f"mv {host_file}.tmp {host_file}\n"
            + f"printf %s {shlex.quote(workspace)} >> {host_file}\n"
        )
        return self._pinned("runner", [runner, "host", "--dir", str(runtime)], preamble)

    def _publish(self) -> None:
        config = self.layout.workspace / ".winter" / "config.toml"
        self.env["BZ_HUB_PORT"] = str(urlsplit(self.env["BZ_HUB_URL"]).port)
        self.env["BZ_FORGE_PORT"] = str(urlsplit(self.env["BZ_FORGE_URL"]).port)
        self.env["BZ_WORKSPACE_ROOT"] = str(self.layout.workspace)
        self.env["BLIZZARD_MOCK_SCRATCH_ROOT"] = str(self.scratch / "t")
        self.env["BZ_TRANSCRIPTS_ROOT"] = str(self.scratch / "t" / "work" / "transcripts")
        names = []
        if self.resettable:
            self.env["BZ_WORKSPACE_ROOT"] = str(self.fixture.workspace)
            self.env["BZ_WORKSPACE_DIR"] = str(self.winter_source)
            names = ["BZ_WORKSPACE_DIR", "BZ_RUNNER_PORT"]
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
                *names,
            ):
                out.write(f"{name} = {json.dumps(self.env[name])}\n")
