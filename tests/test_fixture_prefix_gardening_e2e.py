"""Prefixing a name-only routine through the real hub."""

import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment
from tests.support.fixture_runs import command, report
from tests.test_fixture_apply_e2e import export, get
from tests.test_fixture_apply_e2e import target as target
from tests.test_fixture_gardening_apply_e2e import GARDEN, documents

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]


def test_name_only_routine_links_and_sparse_reapply(target: FixtureApplyEnvironment) -> None:
    directory = documents(target)
    garden = directory / "garden.yaml"
    garden.write_text(GARDEN.replace("slug: prune, name: Prune", "name: prune"))
    report(command(target, "apply", directory, "--prefix", "p-"))
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    state = export(target, tenant)
    routine = next(item for item in state["routines"] if item["slug"] == "p-prune")
    assert routine["name"] == "prune"
    cadence = next(item for item in state["cadences"] if item["slug"] == "p-yearly")
    assert cadence["chores"][0]["routine"] == "p-prune"
    proposals = get(target, "/api/projects/p-orchard/garden-proposals", tenant)["proposals"]
    assert len(proposals) == 4
    assert all(item["routine_name"] == "p-prune" for item in proposals)
    report(command(target, "check", directory, "--prefix", "p-"))
    report(command(target, "apply", directory, "--prefix", "p-"))
