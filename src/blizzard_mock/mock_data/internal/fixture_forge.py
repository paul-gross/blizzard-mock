"""Public mock-forge repository lookup and initial seed operations."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast
from urllib.parse import quote, urlsplit

import httpx2 as httpx
from pydantic import BaseModel, ValidationError

from blizzard_mock.mock_data.domain.fixture.backlog import SeedResult
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment


class ForgeRefusal(ValueError):
    """The forge could not complete a repository operation."""


class _Repository(BaseModel):
    full_name: str
    default_branch: str


class _SeedResult(BaseModel):
    key: str
    created: bool
    number: int | None = None
    head_sha: str | None = None
    merge_commit_sha: str | None = None
    differs: dict[str, object] | None = None


class _SeedResults(BaseModel):
    results: list[_SeedResult]


def _message(response: httpx.Response) -> str | None:
    """The ``message`` a forge error body carries, if it is one."""
    try:
        body: object = response.json()
    except ValueError:
        return None
    message = cast(dict[str, object], body).get("message") if isinstance(body, dict) else None
    return message if isinstance(message, str) and message else None


@dataclass(frozen=True)
class ForgeRepository:
    full_name: str
    default_branch: str


class FixtureForge:
    """Access a forge only after fencing its endpoint against the selected environment."""

    def __init__(
        self, environment: FixtureEnvironment, endpoint: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        environment.validate_forge_url(endpoint)
        parsed = urlsplit(endpoint)
        self._origin = f"{parsed.scheme}://{parsed.netloc}"
        self._transport = transport

    def lookup(self, owner: str, name: str) -> ForgeRepository | None:
        path = f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
        response = self._request("GET", path)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ForgeRefusal(f"forge lookup failed (HTTP {response.status_code})")
        try:
            repo = _Repository.model_validate(response.json(), strict=True)
        except (ValueError, ValidationError):
            raise ForgeRefusal("invalid forge repository response") from None
        if repo.full_name != f"{owner}/{name}":
            raise ForgeRefusal("forge returned a different repository")
        return ForgeRepository(repo.full_name, repo.default_branch)

    def create(self, owner: str, name: str, branch: str, *, at: datetime) -> None:
        """Create a missing repository; callers first use lookup to adopt held history."""
        if at.utcoffset() is None:
            raise ValueError("seed time must include a timezone")
        history: list[dict[str, object]] = [
            {"message": "Initial commit", "author": "fixture", "at": at.isoformat(), "files": {}}
        ]
        if self.seed_history(owner, name, branch, history) != "created":
            raise ForgeRefusal("forge seed failed")

    def seed_history(
        self, owner: str, name: str, branch: str, history: Sequence[Mapping[str, object]], *, check: bool = False
    ) -> Literal["created", "same", "different"]:
        """Seed a repository's history, or with ``check`` only learn what seeding it would answer."""
        response = self._request(
            "POST",
            "/_seed/repos",
            json={"owner": owner, "name": name, "default_branch": branch, "history": list(history)}
            | ({"check": True} if check else {}),
        )
        outcomes: dict[int, Literal["created", "same", "different"]] = {201: "created", 200: "same", 409: "different"}
        outcome = outcomes.get(response.status_code)
        if outcome is None:
            raise ForgeRefusal(f"forge seed failed (HTTP {response.status_code})")
        return outcome

    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> list[SeedResult]:
        """Send one seed batch, written whole or not at all; with ``check``, nothing is written.

        The forge answers one result per label, issue or pull request, in order; a comment's result is its issue's. A
        refused batch carries the forge's own message, which names what it refused.
        """
        response = self._request("POST", "/_seed/batch", json={"items": [dict(item) for item in items], "check": check})
        if response.status_code != 200:
            reason = _message(response)
            raise ForgeRefusal(
                f"forge seed batch failed (HTTP {response.status_code})" + (f": {reason}" if reason else "")
            )
        try:
            answer = _SeedResults.model_validate(response.json(), strict=True)
        except (ValueError, ValidationError):
            raise ForgeRefusal("invalid forge seed batch response") from None
        if len(answer.results) != sum(item.get("op") != "comment" for item in items):
            raise ForgeRefusal("invalid forge seed batch response")
        return [
            SeedResult(r.key, r.created, r.number, r.differs or {}, r.head_sha, r.merge_commit_sha)
            for r in answer.results
        ]

    def probe(self) -> None:
        """Refuse unless the forge answers its liveness route; changes nothing."""
        response = self._request("GET", "/healthz")
        if response.status_code != 200:
            raise ForgeRefusal(f"forge liveness failed (HTTP {response.status_code})")

    def reset(self) -> None:
        """Empty the forge's issue, pull request, and seed state, and its numbering; writes no git."""
        response = self._request("POST", "/_seed/reset")
        if response.status_code != 204:
            raise ForgeRefusal(f"forge reset failed (HTTP {response.status_code})")

    def _request(self, method: str, path: str, *, json: Mapping[str, object] | None = None) -> httpx.Response:
        try:
            with httpx.Client(
                base_url=self._origin, trust_env=False, follow_redirects=False, transport=self._transport
            ) as client:
                return client.request(method, path, json=json)
        except httpx.HTTPError:
            raise ForgeRefusal("forge request failed") from None
