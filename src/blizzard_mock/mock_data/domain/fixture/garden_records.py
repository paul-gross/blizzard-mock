"""The gardening kind's store contribution: historical proposals and their closures as rows and ledger reservations."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import cast

from .. import ids
from ..facts import FactRow
from .application import Intention
from .persistence import EntropyNeed, LedgerEntry, StoreBatch, StoreInputs
from .time import resolve_fixture_instant


def _work(
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        if item.kind not in GardenRecords.kinds or item.action in {"unchanged", "unreconciled"}:
            continue
        previous = ledger.get((tenant, item.kind, item.key, "hub"))
        if item.action == "create" and previous is not None and previous.state == "done":
            previous = None
        yield item, previous


class GardenRecords:
    kinds = frozenset({"proposal"})

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]:
        return tuple(
            EntropyNeed(item.kind, item.key, ids.GARDEN_PROPOSAL_PREFIX, False)
            for item, previous in _work(intentions, tenant, ledger)
            if not item.context.get("id") and not (previous and previous.minted_id)
        )

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch:
        instant = inputs.instant
        timestamp = instant.isoformat()
        rows: list[FactRow] = []
        entries: list[LedgerEntry] = []
        for item, previous in _work(intentions, inputs.tenant, ledger):
            identity = str(
                item.context.get("id")
                or (previous.minted_id if previous else "")
                or inputs.identities[(item.kind, item.key)]
            )
            entries.append(
                LedgerEntry(
                    inputs.tenant,
                    item.kind,
                    item.key,
                    "hub",
                    identity,
                    None,
                    "pending",
                    previous.created_at if previous else timestamp,
                )
            )
            if item.action != "create":
                continue
            anchor = datetime.fromisoformat(previous.created_at) if previous else instant
            rows.append(
                FactRow(
                    "garden_proposals",
                    {
                        "proposal_id": identity,
                        "tenant_id": inputs.tenant,
                        "project_id": item.context["project_id"],
                        "origin": "routine-run",
                        "routine_name": item.value["routine"],
                        "created_by": None,
                        "class": item.value["class"],
                        "title": item.value["title"],
                        "body": item.value["body"],
                        "created_at": resolve_fixture_instant(str(item.value["at"]), anchor),
                        "source_artifact_id": None,
                        "ref": None,
                    },
                )
            )
            closure = cast("Mapping[str, object] | None", item.value.get("closure"))
            if closure is not None:
                minted = closure["kind"] == "accepted" and closure.get("item_outcome") == "minted"
                rows.append(
                    FactRow(
                        "garden_proposal_closures",
                        {
                            "proposal_id": identity,
                            "tenant_id": inputs.tenant,
                            "closure": closure["kind"],
                            "reason": None,
                            "closed_by": item.context["closure_actor_id"],
                            "closed_at": resolve_fixture_instant(str(closure["at"]), anchor),
                            "item_outcome": closure.get("item_outcome"),
                            "source": "hub" if minted else None,
                            "ref": identity if minted else None,
                        },
                    )
                )
        return StoreBatch(rows, entries)
