"""Exercise forge fencing and repository requests over HTTP."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx2 as httpx
import pytest

from blizzard_mock.mock_data.domain.fixture.backlog import SeedResult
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


@pytest.fixture
def lifecycle_forge() -> Iterator[tuple[int, dict[str, int], list[tuple[str, str, bytes]]]]:
    """A forge answering ``/healthz`` and ``/_seed/reset`` with the status the test sets per path."""
    statuses: dict[str, int] = {"/healthz": 200, "/_seed/reset": 204}
    requests: list[tuple[str, str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.reply("GET")

        def do_POST(self) -> None:
            self.reply("POST")

        def reply(self, method: str) -> None:
            requests.append((method, self.path, self.rfile.read(int(self.headers.get("Content-Length") or 0))))
            self.send_response(statuses[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port, statuses, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_probe_and_reset_request_shape(
    lifecycle_forge: tuple[int, dict[str, int], list[tuple[str, str, bytes]]],
) -> None:
    port, _statuses, requests = lifecycle_forge
    client = FixtureForge(environment(port), f"http://127.0.0.1:{port}")
    client.probe()
    client.reset()
    assert requests == [("GET", "/healthz", b""), ("POST", "/_seed/reset", b"")]


@pytest.mark.parametrize(("path", "status"), [("/healthz", 204), ("/healthz", 503), ("/_seed/reset", 200)])
def test_probe_and_reset_refuse_any_other_status(
    lifecycle_forge: tuple[int, dict[str, int], list[tuple[str, str, bytes]]], path: str, status: int
) -> None:
    port, statuses, _requests = lifecycle_forge
    statuses[path] = status
    client = FixtureForge(environment(port), f"http://127.0.0.1:{port}")
    with pytest.raises(ForgeRefusal, match=f"HTTP {status}"):
        client.probe() if path == "/healthz" else client.reset()


_ITEMS: list[dict[str, object]] = [
    {"op": "label", "repo": "org/held", "name": "bug"},
    {"op": "issue", "key": "one", "repo": "org/held", "title": "T", "body": "B", "labels": ["bug"]},
    {"op": "comment", "issue_key": "one", "author": "dana", "at": "2026-01-01T00:00:00+00:00", "body": "C"},
    {"op": "pull", "key": "pull", "repo": "org/held", "branch": "feat", "base": "main", "state": "open"},
]


def _seed_forge(status: int, body: object) -> tuple[list[httpx.Request], httpx.MockTransport]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=body)

    return requests, httpx.MockTransport(handle)


def test_seed_batch_request_shape_and_results() -> None:
    requests, transport = _seed_forge(
        200,
        {
            "results": [
                {"key": "org/held/bug", "created": True},
                {"key": "one", "created": False, "number": 4, "differs": {"title": "Old", "comments": 2}},
                {"key": "pull", "created": True, "number": 5, "head_sha": "abc123", "merge_commit_sha": "def456"},
            ]
        },
    )
    client = FixtureForge(environment(4421), "http://127.0.0.1:4421", transport=transport)
    results = client.seed_batch(_ITEMS, check=True)
    assert results == [
        SeedResult("org/held/bug", True),
        SeedResult("one", False, 4, {"title": "Old", "comments": 2}),
        SeedResult("pull", True, 5, head_sha="abc123", merge_commit_sha="def456"),
    ]
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/_seed/batch")
    assert json.loads(request.content) == {"items": _ITEMS, "check": True}


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (422, {"detail": "comment must accompany its issue"}, r"HTTP 422\)$"),
        (422, {"message": "branch already exists"}, r"HTTP 422\): branch already exists$"),
        (200, {"results": [{"key": "org/held/bug", "created": "yes"}]}, "invalid forge seed batch response"),
        (200, {"results": [{"key": "org/held/bug", "created": True}]}, "invalid forge seed batch response"),
        (200, ["not", "an", "object"], "invalid forge seed batch response"),
    ],
)
def test_seed_batch_refuses_a_failed_or_malformed_answer(status: int, body: object, message: str) -> None:
    _requests, transport = _seed_forge(status, body)
    client = FixtureForge(environment(4421), "http://127.0.0.1:4421", transport=transport)
    with pytest.raises(ForgeRefusal, match=message):
        client.seed_batch(_ITEMS, check=False)


def test_seed_batch_endpoint_is_fenced_before_any_request() -> None:
    requests, transport = _seed_forge(200, {"results": []})
    with pytest.raises(EnvironmentRefusal):
        FixtureForge(environment(4421), "http://127.0.0.1:4422", transport=transport)
    assert requests == []
