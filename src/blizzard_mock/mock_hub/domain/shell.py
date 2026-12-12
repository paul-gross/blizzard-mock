"""The shell attempt fence and evidence the mock accepts on the fleet wire."""

import json
from typing import Literal

from pydantic import BaseModel, Field

from blizzard_mock.mock_hub.domain.models import ChunkState, ChunkStatus


class StaleCheckAttempt(Exception):
    pass


class InvalidCheckToken(Exception):
    pass


def require_attempt(
    chunk: ChunkState,
    *,
    runner_id: str | None,
    route_token: str | None,
    lease_id: str | None,
    epoch: int,
    from_node_id: str,
) -> None:
    if not route_token or route_token != chunk.live_route_token or runner_id != chunk.route_runner_id:
        raise InvalidCheckToken
    if (
        not chunk.claimed
        or chunk.status != ChunkStatus.RUNNING
        or not chunk.is_shell(from_node_id)
        or from_node_id != chunk.current_node_id
        or epoch != chunk.latest_epoch
        or not lease_id
        or lease_id != chunk.shell_lease_id
    ):
        raise StaleCheckAttempt


class _Tail(BaseModel, extra="forbid", strict=True):
    text: str
    truncated: bool

    def bounded(self) -> bool:
        # Each replacement character may have come from a single invalid byte.
        try:
            return len(self.text.replace("\ufffd", "?").encode("utf-8")) <= 8192
        except UnicodeEncodeError:
            return False


class _Result(BaseModel, extra="forbid", strict=True):
    repository_id: str | None
    repository_slug: str | None
    repository_name: str | None
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    exit_code: int | None
    timed_out: bool
    passed: bool
    stdout: _Tail
    stderr: _Tail

    def coherent(self) -> bool:
        identity = (self.repository_id, self.repository_slug, self.repository_name)
        return (
            (all(part is None for part in identity) or all(part and part.strip() for part in identity))
            and self.timed_out == (self.exit_code is None)
            and self.passed == (self.exit_code == 0)
            and self.stdout.bounded()
            and self.stderr.bounded()
        )


class _Report(BaseModel, extra="forbid", strict=True):
    version: int = Field(ge=1, le=1)
    outcome: Literal["pass", "fail"]
    summary: str
    results: list[_Result]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate check-report field")
    return fields


def validated_report(artifacts: list[dict[str, object]], choice: str) -> str | None:
    if len(artifacts) != 1:
        return None
    artifact = artifacts[0]
    content = artifact.get("content")
    if (
        artifact.get("name") != "check-report"
        or artifact.get("kind") != "asset"
        or artifact.get("attached", False) is not False
        or not isinstance(content, str)
        or any(artifact.get(key) is not None for key in ("forge", "repo", "branch_name", "commit_hash"))
    ):
        return None
    try:
        report = _Report.model_validate(json.loads(content, object_pairs_hook=_unique_fields))
    except (ValueError, RecursionError):
        return None
    total = len(report.results)
    passed = sum(result.passed for result in report.results)
    if (
        report.outcome != choice
        or choice != ("pass" if total == passed else "fail")
        or report.summary != (f"{passed}/{total} checks passed" if total else "No checks run")
        or len({(result.repository_id, result.slug) for result in report.results}) != total
        or not all(result.coherent() for result in report.results)
    ):
        return None
    return content
