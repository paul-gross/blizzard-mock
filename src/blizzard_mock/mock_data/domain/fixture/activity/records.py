"""The activity kind's store contribution: the chunks the plan creates, as rows and pending ledger reservations."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import cast

from ...facts import FactRow
from ...ids import CHUNK_PREFIX
from ..application import Intention
from ..models import Chunk
from ..persistence import EntropyNeed, LedgerEntry, StoreBatch, StoreInputs
from .handler import WorkRef
from .rows import Placement, compose_chunk_rows

KIND = "chunk"


def _work(
    intentions: Sequence[Intention], tenant: str, ledger: Mapping[tuple[str, str, str, str], LedgerEntry]
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        if item.kind != KIND or item.action not in {"create", "adopt"}:
            continue
        previous = ledger.get((tenant, KIND, item.key, "hub"))
        if previous is not None and previous.state == "done":
            previous = None
        yield item, previous


def _record(item: Intention) -> Chunk:
    return cast(Chunk, item.context["record"])


def _held_id(ledger: Mapping[tuple[str, str, str, str], LedgerEntry], tenant: str, kind: str, key: str) -> str | None:
    entry = ledger.get((tenant, kind, key, "hub"))
    return None if entry is None else entry.minted_id


class ActivityRecords:
    """Chunks the plan creates, as rows and pending ledger reservations; an adopted pending one is reserved again so
    the batch marks it done."""

    kinds = frozenset({KIND})

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]:
        needs: list[EntropyNeed] = []
        for item, _ in _work(intentions, tenant, ledger):
            if item.action != "create":
                continue
            prefix = "" if item.context.get("id") else CHUNK_PREFIX
            token = _record(item).runner is not None
            if prefix or token:
                needs.append(EntropyNeed(KIND, item.key, prefix, token))
        return tuple(needs)

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch:
        timestamp = inputs.instant.isoformat()
        work = list(_work(intentions, inputs.tenant, ledger))
        ids = {item.key: str(item.context.get("id") or inputs.identities[(KIND, item.key)]) for item, _ in work}
        rows: list[FactRow] = []
        entries: list[LedgerEntry] = []
        for item, previous in work:
            entries.append(
                LedgerEntry(
                    inputs.tenant,
                    KIND,
                    item.key,
                    "hub",
                    ids[item.key],
                    None,
                    "pending",
                    previous.created_at if previous else timestamp,
                )
            )
            if item.action != "create":
                continue
            anchor = datetime.fromisoformat(previous.created_at) if previous else inputs.instant
            rows += self._rows(item, ids, ledger, inputs, anchor)
        return StoreBatch(rows, entries)

    def _rows(
        self,
        item: Intention,
        ids: Mapping[str, str],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
        anchor: datetime,
    ) -> list[FactRow]:
        chunk = _record(item)
        context = item.context
        project, urgency, graph = str(context["project"]), str(context["urgency"]), str(context["graph"])
        structure = inputs.graphs.get(graph)
        if structure is None:
            raise ValueError(f"the hub holds no graph {graph}")
        project_id = _hub_id(inputs, "project", project)
        sources = [(_hub_id(inputs, "source", ref.source), ref) for ref in cast(Sequence[WorkRef], context["work"])]
        refs = [(source, _number(inputs, ref)) for source, ref in sources]

        def runner_id(key: str | None) -> str | None:
            if key is None:
                return None
            found = inputs.identities.get(("runner", key)) or _held_id(ledger, inputs.tenant, "runner", key)
            if found is None:
                raise ValueError(f"no id for runner {key}")
            return found

        def prerequisite(key: str) -> str:
            found = ids.get(key) or inputs.identities.get((KIND, key)) or _held_id(ledger, inputs.tenant, KIND, key)
            if found is None:
                raise ValueError(f"no id for chunk {key}")
            return found

        decision = getattr(chunk, "decision", None)
        placement = Placement(
            chunk_id=ids[item.key],
            graph=structure,
            project_id=project_id,
            urgency_id=_hub_id(inputs, "urgency", urgency),
            runner_id=runner_id(chunk.runner),
            imposer_id=runner_id(decision.imposed_by) if decision is not None else None,
            refs=refs,
            prerequisites=[prerequisite(key) for key in cast(Sequence[str], context["after"])],
            token_hash=inputs.token_hashes.get((KIND, item.key)),
            project_created=inputs.project_created.get(project_id),
            source_linked=inputs.source_links.get((project_id, sources[0][0])) if sources else None,
        )
        return compose_chunk_rows(
            chunk,
            placement,
            anchor,
            usernames=cast(Mapping[str, str], context["usernames"]),
            contents=cast(Mapping[int, str], context["contents"]),
            workspace=chunk.runner or "workspace",
        )


def _hub_id(inputs: StoreInputs, kind: str, key: str) -> str:
    found = inputs.hub_ids.get((kind, key))
    if found is None:
        raise ValueError(f"the hub holds no {kind} {key}")
    return found


def _number(inputs: StoreInputs, ref: WorkRef) -> str:
    ledger_id = inputs.issue_ids.get(ref.key)
    if ledger_id is None:
        raise ValueError(f"no forge number for issue {ref.key}")
    return ledger_id.rsplit("#", 1)[1]
