"""The full-format world applied to an isolated hub, mock forge and live runner."""

from __future__ import annotations

from collections.abc import Iterator

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, provisioned_target
from tests.test_fixture_activity_self_e2e import invariants, start_runner, tick
from tests.test_fixture_apply_e2e import MOCK, command, observed_apply, report

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK, "f") as environment:
        yield environment


def test_a_world_using_every_field_applies_and_its_rerun_writes_nothing(target: FixtureApplyEnvironment) -> None:
    world = MOCK / "tests/support/full_format"
    synced = httpx.post(target.env["BZ_HUB_URL"] + "/api/admin/graphs/sync", trust_env=False, timeout=60)
    assert synced.status_code == 200 and synced.json()["ok"], synced.text
    host_url, runner_url = start_runner(target)
    tick(runner_url)

    applied = report(command(target, "apply", world))

    assert applied["unreconciled"] == [] and applied["created"]["chunk"] == 11, applied
    invariants(target, host_url)
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, world, writes))
    assert not any(again["created"].values()) and again["unreconciled"] == [], again
    assert writes.read_text() == ""
