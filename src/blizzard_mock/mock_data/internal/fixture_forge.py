"""Public mock-forge repository lookup and initial seed operations."""

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote, urlsplit

import httpx2 as httpx
from pydantic import BaseModel, ValidationError

from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment


class ForgeRefusal(ValueError):
    """The forge could not complete a repository operation."""


class _Repository(BaseModel):
    full_name: str
    default_branch: str


@dataclass(frozen=True)
class ForgeRepository:
    full_name: str
    default_branch: str


class FixtureForge:
    """Access a forge only after fencing its endpoint against the selected environment."""

    def __init__(self, environment: FixtureEnvironment, endpoint: str) -> None:
        environment.validate_forge_url(endpoint)
        parsed = urlsplit(endpoint)
        self._origin = f"{parsed.scheme}://{parsed.netloc}"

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
        response = self._request(
            "POST",
            "/_seed/repos",
            json={
                "owner": owner,
                "name": name,
                "default_branch": branch,
                "history": [{"message": "Initial commit", "author": "fixture", "at": at.isoformat(), "files": {}}],
            },
        )
        if response.status_code != 201:
            raise ForgeRefusal(f"forge seed failed (HTTP {response.status_code})")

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

    def _request(self, method: str, path: str, *, json: dict[str, object] | None = None) -> httpx.Response:
        try:
            with httpx.Client(base_url=self._origin, trust_env=False, follow_redirects=False) as client:
                return client.request(method, path, json=json)
        except httpx.HTTPError:
            raise ForgeRefusal("forge request failed") from None
