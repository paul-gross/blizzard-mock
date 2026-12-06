"""Add independently observable forge repository effects to a fixture plan."""

from collections.abc import Callable, Mapping

from ..domain.fixture.application import ApplicationPlan, Intention
from .fixture_forge import ForgeRepository
from .fixture_ledger import ENV_GLOBAL, LedgerEntry, LedgerKey


def plan_forge_repositories(
    plan: ApplicationPlan,
    lookup: Callable[[str, str], ForgeRepository | None],
    ledger: Mapping[LedgerKey, LedgerEntry],
) -> tuple[ApplicationPlan, tuple[tuple[Intention, bool, bool], ...]]:
    """Plan forge effects independently of the corresponding hub intentions.

    The mock forge is shared by every tenant, so its rows are read under no tenant.
    """
    intentions: list[Intention] = []
    repositories: list[tuple[Intention, bool, bool]] = []
    stood_in = {
        (str(item.context["owner"]), str(item.context["repo"]))
        for item in plan.intentions
        if item.kind == "codebase" and item.action == "create"
    }
    blocked = {item.key for item in plan.intentions if item.kind == "repository" and item.action == "unreconciled"}
    for item in plan.intentions:
        intentions.append(item)
        if item.kind != "repository" or item.key in blocked:
            continue
        found = lookup(str(item.context["owner"]), str(item.context["repo"]))
        entry = ledger.get((ENV_GLOBAL, "repository", item.key, "forge"))
        acknowledged = (
            entry is not None and entry.state == "done" and found is not None and entry.minted_id == found.full_name
        )
        # A codebase created in this apply holds the repository's history, so the initial commit is not made.
        exists = found is not None or (str(item.context["owner"]), str(item.context["repo"])) in stood_in
        action = "unchanged" if acknowledged else "adopt" if exists else "create"
        intentions.append(Intention("forge_repository", item.key, action, context=item.context))
        repositories.append((item, exists, acknowledged))
    return ApplicationPlan(tuple(intentions), plan.differences), tuple(repositories)
