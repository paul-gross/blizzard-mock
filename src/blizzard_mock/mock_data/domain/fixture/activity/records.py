"""The activity kind's store contribution: the chunks and events the plan creates, as rows and pending ledger
reservations."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import cast

from ...facts import FactRow
from ...ids import CHUNK_PREFIX, EVENT_PREFIX
from ..application import Intention
from ..models import Chunk
from ..persistence import EntropyNeed, ForgePull, LedgerEntry, StoreBatch, StoreInputs
from .delivery import PlannedPull, PullFacts
from .handler import WorkRef
from .rows import Placement, compose_chunk_rows
from .self_runner import SELF, SelfRunner, imposed_by
from .usage_events import PlannedEvent, PlannedUsage
from .usage_events.events import KIND as EVENT
from .usage_events.events import event_row

KIND = "chunk"
#: The actions that record a chunk; ``create`` and ``adopt-write`` also write its rows.
_WRITES = frozenset({"create", "adopt", "adopt-write"})
_ROWS = frozenset({"create", "adopt-write"})


def _work(
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    kind: str = KIND,
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        if item.kind != kind or item.action not in _WRITES:
            continue
        previous = ledger.get((tenant, kind, item.key, "hub"))
        if previous is not None and previous.state == "done":
            previous = None
        yield item, previous


def _record(item: Intention) -> Chunk:
    return cast(Chunk, item.context["record"])


def _held_id(ledger: Mapping[tuple[str, str, str, str], LedgerEntry], tenant: str, kind: str, key: str) -> str | None:
    entry = ledger.get((tenant, kind, key, "hub"))
    return None if entry is None else entry.minted_id


class ActivityRecords:
    """Chunks and events the plan creates, as rows and pending ledger reservations; an adopted pending one is reserved
    again so the batch marks it done."""

    kinds = frozenset({KIND, EVENT})

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]:
        needs: list[EntropyNeed] = []
        for item, _ in _work(intentions, tenant, ledger):
            if item.action not in _ROWS:
                continue
            prefix = "" if item.context.get("id") or item.action == "adopt-write" else CHUNK_PREFIX
            token = _record(item).runner is not None
            if prefix or token:
                needs.append(EntropyNeed(KIND, item.key, prefix, token))
        needs += [
            EntropyNeed(EVENT, item.key, EVENT_PREFIX, False)
            for item, _ in _work(intentions, tenant, ledger, EVENT)
            if item.action == "create" and not item.context.get("id")
        ]
        return tuple(needs)

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch:
        timestamp = inputs.instant.isoformat()
        work = list(_work(intentions, inputs.tenant, ledger))
        ids = {item.key: self._id(item, inputs) for item, _ in work}
        # A held chunk the apply leaves as it is is named by the id it holds, recorded or not.
        named = {**_held_chunks(intentions), **ids}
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
            if item.action not in _ROWS:
                continue
            anchor = datetime.fromisoformat(previous.created_at) if previous else inputs.instant
            rows += self._rows(item, named, ledger, inputs, anchor)
        for item, previous in _work(intentions, inputs.tenant, ledger, EVENT):
            event_id = str(item.context.get("id") or inputs.identities[(EVENT, item.key)])
            created = previous.created_at if previous else timestamp
            entries.append(LedgerEntry(inputs.tenant, EVENT, item.key, "hub", event_id, None, "pending", created))
            if item.action == "create":
                rows.append(_event_row(item, event_id, datetime.fromisoformat(created), named, ledger, inputs))
        return StoreBatch(rows, entries)

    @staticmethod
    def _id(item: Intention, inputs: StoreInputs) -> str:
        """The chunk's id: the one reserved or held, the hub's for the hub item it adopts, else the one minted."""
        found = item.context.get("id")
        if not found and "hub_item" in item.context:
            found = inputs.hub_item_chunks.get(str(item.context["hub_item"]))
            if not found:
                raise ValueError(f"the hub minted no chunk for hub item {item.context['hub_item']}")
        return str(found or inputs.identities[(KIND, item.key)])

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
        work = cast(Sequence[WorkRef], context["work"])
        sources = [(_source_id(inputs, ref), ref) for ref in work]
        refs = [(source, _number(inputs, ref)) for source, ref in sources]

        def runner_id(key: str | None) -> str | None:
            if key is None:
                return None
            if key == SELF:
                return cast(SelfRunner, context["self"]).runner_id
            return _runner_id(key, ledger, inputs)

        def prerequisite(key: str) -> str:
            return _chunk_id(key, ids, ledger, inputs)

        placement = Placement(
            chunk_id=ids[item.key],
            graph=structure,
            project_id=project_id,
            urgency_id=_hub_id(inputs, "urgency", urgency),
            runner_id=runner_id(chunk.runner),
            imposer_id=runner_id(imposed_by(chunk)),
            refs=refs,
            prerequisites=[prerequisite(key) for key in cast(Sequence[str], context["after"])],
            token_hash=inputs.token_hashes.get((KIND, item.key)),
            project_created=inputs.project_created.get(project_id),
            source_linked=inputs.source_links.get((project_id, sources[0][0])) if sources else None,
            adopted=item.action == "adopt-write",
            pulls=_pulls(item, inputs),
            usage=cast(Sequence[PlannedUsage], context.get("usage", ())),
        )
        return compose_chunk_rows(
            chunk,
            placement,
            anchor,
            usernames=cast(Mapping[str, str], context["usernames"]),
            contents=cast(Mapping[int, str], context["contents"]),
            workspace=cast(SelfRunner, context["self"]).workspaces[project]
            if chunk.runner == SELF
            else str(context.get("workspace") or chunk.runner or "workspace"),
        )


def _held_chunks(intentions: Sequence[Intention]) -> dict[str, str]:
    return {
        item.key: str(item.context["id"])
        for item in intentions
        if item.kind == KIND and item.action not in _WRITES and item.context.get("id")
    }


def _runner_id(key: str, ledger: Mapping[tuple[str, str, str, str], LedgerEntry], inputs: StoreInputs) -> str:
    found = inputs.identities.get(("runner", key)) or _held_id(ledger, inputs.tenant, "runner", key)
    if found is None:
        raise ValueError(f"no id for runner {key}")
    return found


def _chunk_id(
    key: str, ids: Mapping[str, str], ledger: Mapping[tuple[str, str, str, str], LedgerEntry], inputs: StoreInputs
) -> str:
    found = ids.get(key) or inputs.identities.get((KIND, key)) or _held_id(ledger, inputs.tenant, KIND, key)
    if found is None:
        raise ValueError(f"no id for chunk {key}")
    return found


def _event_row(
    item: Intention,
    event_id: str,
    anchor: datetime,
    ids: Mapping[str, str],
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    inputs: StoreInputs,
) -> FactRow:
    """An event's row, its chunk resolved through the same ids a prerequisite is."""
    event = cast(PlannedEvent, item.context["record"])
    chunk_id = None if event.chunk is None else _chunk_id(event.chunk, ids, ledger, inputs)
    if event.runner == SELF:
        runner_id: str | None = cast(SelfRunner, item.context["self"]).runner_id
    else:
        runner_id = None if event.runner is None else _runner_id(event.runner, ledger, inputs)
    return event_row(event, event_id, event.at(anchor), chunk_id, runner_id)


def _pulls(item: Intention, inputs: StoreInputs) -> list[PullFacts]:
    """Each declared pull request as the forge holds it: as its check answered, else as its write returned."""
    found: list[PullFacts] = []
    for pull in cast(Sequence[PlannedPull], item.context.get("pulls", ())):
        forge = _forge_pull(pull, inputs)
        if forge is None:
            raise ValueError(f"the forge returned no number and head for pull request {pull.key}")
        if pull.state == "merged" and forge.merge_commit_sha is None:
            raise ValueError(f"the forge returned no merge commit for merged pull request {pull.key}")
        found.append(
            PullFacts(
                pull.index,
                pull.slug,
                pull.repo,
                pull.branch,
                pull.state,
                forge.number,
                forge.head_sha,
                pull.api_base,
                forge.merge_commit_sha,
            )
        )
    return found


def _forge_pull(pull: PlannedPull, inputs: StoreInputs) -> ForgePull | None:
    held = pull.held
    if held is None:
        return inputs.pulls.get(pull.key)
    if held.number is None or held.head_sha is None:
        return None
    return ForgePull(held.number, held.head_sha, held.merge_commit_sha)


def _hub_id(inputs: StoreInputs, kind: str, key: str) -> str:
    found = inputs.hub_ids.get((kind, key))
    if found is None:
        raise ValueError(f"the hub holds no {kind} {key}")
    return found


def _source_id(inputs: StoreInputs, ref: WorkRef) -> str:
    return ref.source if ref.kind == "hub_item" else _hub_id(inputs, "source", ref.source)


def _number(inputs: StoreInputs, ref: WorkRef) -> str:
    if ref.kind == "hub_item":
        found = inputs.hub_item_refs.get(ref.key)
        if found is None:
            raise ValueError(f"no ref for hub item {ref.key}")
        return found
    ledger_id = inputs.issue_ids.get(ref.key)
    if ledger_id is None:
        raise ValueError(f"no forge number for issue {ref.key}")
    return ledger_id.rsplit("#", 1)[1]
