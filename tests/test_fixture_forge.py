"""Exercise forge fencing and repository requests over HTTP."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from blizzard_mock.mock_data.internal.fixture_environment import EnvironmentRefusal, FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_forge import FixtureForge, ForgeRefusal


@pytest.fixture
def forge() -> Iterator[tuple[int, list[tuple[str, str, object]]]]:
    requests: list[tuple[str, str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(("GET", self.path, None))
            if self.path == "/repos/org/held":
                self.reply(200, {"full_name": "org/held", "default_branch": "trunk"})
            elif self.path == "/repos/org/redirect":
                self.send_response(302)
                self.send_header("Location", "/repos/org/held")
                self.end_headers()
            else:
                self.reply(404, {})

        def do_POST(self) -> None:
            body: object = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(("POST", self.path, body))
            self.reply(201, {})

        def reply(self, status: int, body: object) -> None:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def environment(port: int) -> FixtureEnvironment:
    return FixtureEnvironment({"BZ_FORGE_PORT": str(port)}, "", "", Path("/"), Path("/"))


def test_lookup_and_seed_request_census(forge: tuple[int, list[tuple[str, str, object]]]) -> None:
    port, requests = forge
    client = FixtureForge(environment(port), f"http://127.0.0.1:{port}")
    held = client.lookup("org", "held")
    assert held is not None and held.default_branch == "trunk"
    assert client.lookup("org", "new") is None
    client.create("org", "new", "develop", at=datetime(2024, 1, 1, tzinfo=UTC))
    assert requests == [
        ("GET", "/repos/org/held", None),
        ("GET", "/repos/org/new", None),
        (
            "POST",
            "/_seed/repos",
            {
                "owner": "org",
                "name": "new",
                "default_branch": "develop",
                "history": [
                    {"message": "Initial commit", "author": "fixture", "at": "2024-01-01T00:00:00+00:00", "files": {}}
                ],
            },
        ),
    ]


def test_fence_redirect_and_proxy(
    forge: tuple[int, list[tuple[str, str, object]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    port, requests = forge
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with pytest.raises(EnvironmentRefusal):
        FixtureForge(environment(port), "http://example.com:80")
    with pytest.raises(EnvironmentRefusal):
        FixtureForge(environment(port), f"http://127.0.0.1:{port + 1}")
    client = FixtureForge(environment(port), f"http://127.0.0.1:{port}")
    with pytest.raises(ForgeRefusal, match="302"):
        client.lookup("org", "redirect")
    assert requests == [("GET", "/repos/org/redirect", None)]
