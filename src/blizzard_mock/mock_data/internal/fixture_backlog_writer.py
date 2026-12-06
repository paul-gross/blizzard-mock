"""Write a planned backlog: its forge batches, each followed by its ledger rows."""

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast

from ..domain.fixture.application import Intention
from ..domain.fixture.backlog import FORGE_KINDS, ForgeItem, SeedResult
from .fixture_ledger import ENV_GLOBAL


class SeedForge(Protocol):
    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> Sequence[SeedResult]: ...


class Record(Protocol):
    def __call__(self, tenant_id: str, kind: str, key: str, store: str = "hub", *, minted_id: str) -> None: ...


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
                minted = str(result.number)
            record(ENV_GLOBAL, item.kind, item.key, store="forge", minted_id=minted)
