"""Write a planned backlog: its forge batches, each followed by its ledger rows, and its hub items, each between a
pending row and its confirmation; and the pull requests of the activity chunks the plan writes, a batch per request."""

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast

from ..domain.fixture.activity.delivery import PlannedPull
from ..domain.fixture.application import Intention
from ..domain.fixture.backlog import FORGE_KINDS, ForgeItem, SeedResult, issue_ledger_id
from .fixture_ledger import ENV_GLOBAL


class SeedForge(Protocol):
    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> Sequence[SeedResult]: ...


class Record(Protocol):
    def __call__(
        self,
        tenant_id: str,
        kind: str,
        key: str,
        store: str = "hub",
        *,
        minted_id: str | None,
        after_ref: int | None = None,
    ) -> None: ...


class PostHubItem(Protocol):
    """Mint one hub item in ``project`` and answer the id of the chunk minted with it."""

    def __call__(self, project: str, body: Mapping[str, object]) -> str: ...


def write_hub_items(
    intentions: Sequence[Intention], tenant: str, next_ref: Callable[[], int], post: PostHubItem, record: Record
) -> None:
    """Post each hub item to create, one per request, and record each item's minted chunk.

    Before its POST an item's row is committed ``pending`` with the tenant's ``hub`` counter as it stands, so a rerun
    after a POST whose answer was lost finds the item among those minted since. An adopted item is recorded only.
    """
    for item in intentions:
        if item.kind != "hub_item":
            continue
        if item.action == "adopt":
            record(tenant, item.kind, item.key, minted_id=str(item.context["minted_id"]))
        elif item.action == "create":
            record(tenant, item.kind, item.key, minted_id=None, after_ref=next_ref())
            chunk = post(str(item.context["project"]), item.value)
            record(tenant, item.kind, item.key, minted_id=chunk)


def write_forge_items(intentions: Sequence[Intention], forge: Callable[[], SeedForge], record: Record) -> None:
    """Send each batch's created items in one request, then record every label and issue of the batch.

    A batch with nothing to create sends nothing; the forge's seed keys are authoritative, so an item it already held
    is recorded under the number its check answered. Forge rows belong to no tenant.
    """
    batches: dict[int, list[Intention]] = {}
    for item in intentions:
        if item.kind in FORGE_KINDS and item.action in {"create", "adopt"}:
            batches.setdefault(cast(int, item.context["batch"]), []).append(item)
    if not batches:
        return
    client = forge()
    for index in sorted(batches):
        batch = batches[index]
        creates = [item for item in batch if item.action == "create"]
        written: dict[str, SeedResult] = {}
        if creates:
            items = [entry for item in creates for entry in cast(tuple[ForgeItem, ...], item.context["items"])]
            written = {result.key: result for result in client.seed_batch(items, check=False)}
        for item in batch:
            if item.action == "adopt":
                minted = str(item.context["minted_id"])
            elif item.kind == "label":
                minted = item.key
            else:
                result = written.get(item.key)
                if result is None or result.number is None:
                    raise ValueError(f"forge returned no number for issue {item.key}")
                repo = str(cast(tuple[ForgeItem, ...], item.context["items"])[0]["repo"])
                minted = issue_ledger_id(repo, result.number)
            record(ENV_GLOBAL, item.kind, item.key, store="forge", minted_id=minted)


def write_pulls(intentions: Sequence[Intention], forge: Callable[[], SeedForge]) -> dict[str, tuple[int, str]]:
    """Send the pull requests of each chunk the plan writes that the forge does not hold, one request per check batch,
    and answer each one's number and ``head_sha`` by its seed key.

    A pull request is written only with its chunk, before the chunk's rows, so one an apply stopped after writing is
    found by the next apply's check and not sent again."""
    batches: dict[int, list[PlannedPull]] = {}
    for item in intentions:
        if item.kind != "chunk" or item.action not in {"create", "adopt-write"}:
            continue
        for pull in cast(Sequence[PlannedPull], item.context.get("pulls", ())):
            if pull.held is None:
                batches.setdefault(pull.batch, []).append(pull)
    if not batches:
        return {}
    client = forge()
    written: dict[str, tuple[int, str]] = {}
    for index in sorted(batches):
        pulls = batches[index]
        results = client.seed_batch([pull.item for pull in pulls], check=False)
        for pull, result in zip(pulls, results, strict=True):
            if result.key != pull.key or result.number is None or result.head_sha is None:
                raise ValueError(f"forge returned no number and head for pull request {pull.key}")
            written[pull.key] = (result.number, result.head_sha)
    return written
