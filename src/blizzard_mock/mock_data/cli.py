"""The mock-data CLI (``blizzard-mock-data``).

A tool *for agents* to set up test cases repeatably against the real
hub/runner stores. Operates on domain models, not raw tables, and reflects
the live store's schema at runtime rather than importing ``blizzard``.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import SupportsInt, cast

import click
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from blizzard_mock.clock import Clock, FixedClock, SystemClock
from blizzard_mock.harness_identity import CLAUDE_CODE_HARNESS_ID
from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.hub.artifact_seed import KINDS as ARTIFACT_KINDS
from blizzard_mock.mock_data.domain.hub.artifact_seed import ArtifactCompositionError, compose_artifact
from blizzard_mock.mock_data.domain.hub.bounce_seed import (
    BOUNCE_CAUSES,
    CAUSE_CONFLICT,
    BounceCompositionError,
    compose_bounce,
)
from blizzard_mock.mock_data.domain.hub.chunk_seed import (
    ESCALATION_CAUSES,
    STATUSES,
    ChunkCompositionError,
    compose_chunk,
)
from blizzard_mock.mock_data.domain.hub.decision_seed import DecisionChoice, DecisionCompositionError, compose_decision
from blizzard_mock.mock_data.domain.hub.escalation_seed import (
    CAUSE_RETRIES,
    CAUSES,
    EscalationCompositionError,
    compose_escalation,
)
from blizzard_mock.mock_data.domain.hub.event_seed import (
    SEVERITIES,
    EventCompositionError,
    compose_event,
    is_hub_event_kind,
)
from blizzard_mock.mock_data.domain.hub.garden_proposal_seed import (
    CLOSURE_ACCEPTED_MINTED,
    GardenProposalCompositionError,
    compose_garden_proposal,
)
from blizzard_mock.mock_data.domain.hub.garden_proposal_seed import (
    CLOSURES as GARDEN_PROPOSAL_CLOSURES,
)
from blizzard_mock.mock_data.domain.hub.garden_proposal_seed import (
    DEFAULT_CLOSED_BY as GARDEN_PROPOSAL_DEFAULT_CLOSED_BY,
)
from blizzard_mock.mock_data.domain.hub.graph_seed import (
    ACTION_COLUMN,
    DEFAULT_GRAPH_NAME,
    GraphCompositionError,
    GraphContext,
    compose_graph,
    hydrate_graph_context,
)
from blizzard_mock.mock_data.domain.hub.lease_seed import compose_epoch_owner_row, compose_lease_row
from blizzard_mock.mock_data.domain.hub.question_seed import QuestionCompositionError, compose_question
from blizzard_mock.mock_data.domain.hub.runner_pause_seed import RunnerPauseCompositionError, compose_runner_pause
from blizzard_mock.mock_data.domain.hub.runner_registration_seed import SEED_RUNNER_NAME, compose_runner_registration
from blizzard_mock.mock_data.domain.hub.runner_subscription_seed import (
    compose_declared_roster,
    compose_subscription_miss,
    compose_subscription_sample,
)
from blizzard_mock.mock_data.domain.hub.scenario_seed import (
    DEFAULT_CHUNKS,
    ScenarioCompositionError,
    compose_board_scenario,
)
from blizzard_mock.mock_data.domain.hub.usage_seed import KINDS as USAGE_KINDS
from blizzard_mock.mock_data.domain.hub.usage_seed import UsageCompositionError, compose_usage
from blizzard_mock.mock_data.domain.ids import SEED_RUNNER_ID, seeded_rng
from blizzard_mock.mock_data.domain.runner.lease_seed import ESCALATED, ESCALATION_REASONS
from blizzard_mock.mock_data.domain.runner.lease_seed import compose_lease as compose_runner_lease
from blizzard_mock.mock_data.domain.runner.local_pause_seed import compose_local_pause
from blizzard_mock.mock_data.domain.runner.scenario_seed import (
    RunnerFleetCompositionError,
    compose_runner_fleet,
    minimum_chunks_for_mirror,
)
from blizzard_mock.mock_data.domain.runner.transcript_segment_seed import (
    compose_final_marker,
    compose_transcript_segment,
)
from blizzard_mock.mock_data.domain.runner.usage_seed import UsageCompositionError as RunnerUsageCompositionError
from blizzard_mock.mock_data.domain.runner.usage_seed import compose_usage as compose_runner_usage
from blizzard_mock.mock_data.domain.schema_contract import SchemaDriftError, require_column
from blizzard_mock.mock_data.domain.seeding import (
    CLEAR_EVERYTHING,
    ProjectResolutionError,
    RunnerResolutionError,
    SeedIntegrityError,
    SeedService,
    TenantResolutionError,
    hub_reset_boundary,
)
from blizzard_mock.mock_data.domain.store_targets import HUB, RUNNER, STORE_TARGETS, store_mismatch_message
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore, create_seed_engine, hub_global_tables
from blizzard_mock.mock_data.internal.runtime_config import RuntimeConfigError, resolve_db_url, resolve_runner_id

_STORE_CHOICES = click.Choice(["hub", "runner"])
_STATUS_CHOICES = click.Choice(STATUSES)
_USAGE_KIND_CHOICES = click.Choice(USAGE_KINDS)
_ARTIFACT_KIND_CHOICES = click.Choice(ARTIFACT_KINDS)
_SEVERITY_CHOICES = click.Choice(SEVERITIES)
_CAUSE_CHOICES = click.Choice(CAUSES)
_BOUNCE_CAUSE_CHOICES = click.Choice(BOUNCE_CAUSES)
_GARDEN_PROPOSAL_CLOSURE_CHOICES = click.Choice(GARDEN_PROPOSAL_CLOSURES)
_COMPOSITION_ERRORS = (
    SchemaDriftError,
    SeedIntegrityError,
    ChunkCompositionError,
    GraphCompositionError,
    UsageCompositionError,
    RunnerUsageCompositionError,
    ArtifactCompositionError,
    EscalationCompositionError,
    BounceCompositionError,
    QuestionCompositionError,
    DecisionCompositionError,
    EventCompositionError,
    RunnerPauseCompositionError,
    ScenarioCompositionError,
    RunnerFleetCompositionError,
    GardenProposalCompositionError,
    RunnerResolutionError,
    TenantResolutionError,
    ProjectResolutionError,
)

#: Fallback ``event_log.runner_id`` when ``create event`` gets neither ``--runner-id``
#: nor a ``--chunk`` whose lease history names one, for a kind that is not hub-level.
_DEFAULT_EVENT_RUNNER_ID = SEED_RUNNER_ID

#: Fixed clock instant any ``--seed``\ ed verb pins to, so two invocations at
#: the same seed compose byte-identical timestamps and ids.
_SEEDED_CLOCK_ANCHOR = datetime(2024, 1, 1, tzinfo=UTC)


def _seeded_clock(seed: int | None) -> Clock:
    """Pin the clock with the RNG: ``ids.ulid`` draws time from it.

    See ``test_create_graph_same_seed_mints_the_same_id_across_two_stores``."""
    return FixedClock(_SEEDED_CLOCK_ANCHOR) if seed is not None else SystemClock()


def _require_store(concept: str, store: str) -> None:
    """Refuse ``--store`` when ``concept`` doesn't live there — the one seam every
    verb routes its store check through (``domain/store_targets.py``, ``canon:one-owner``)."""
    allowed = STORE_TARGETS[concept]
    if store not in allowed:
        raise click.UsageError(store_mismatch_message(concept, allowed))


def _resolve_url(store: str, url: str | None, runtime_dir: str | None) -> str:
    if runtime_dir:
        try:
            return resolve_db_url(Path(runtime_dir), store=store)
        except RuntimeConfigError as exc:
            raise click.ClickException(str(exc)) from exc
    if not url:
        raise click.UsageError("no store URL — pass --url, --dir, or set DATABASE_URL (sqlite path or postgres DSN)")
    return url


def _resolve_fleet_url(store: str, url: str | None, runtime_dir: str | None, *, url_flag: str, dir_flag: str) -> str:
    """Resolve one of ``scenario fleet``'s two explicit store targets. Unlike every
    other verb's ``--url``, this has no ``$DATABASE_URL`` fallback — one env var
    cannot name two stores, and silently pointing both halves at one store is the
    failure mode worth designing out."""
    if runtime_dir:
        try:
            return resolve_db_url(Path(runtime_dir), store=store, url_advice=url_flag)
        except RuntimeConfigError as exc:
            raise click.ClickException(str(exc)) from exc
    if not url:
        raise click.UsageError(f"pass {url_flag} or {dir_flag} — scenario fleet takes no $DATABASE_URL fallback")
    return url


def _resolve_fleet_runner_id(runner_id: str | None, runtime_dir: str | None) -> str:
    """Resolve the runner id ``scenario fleet`` pins every mirrored fact to.
    ``--runner-dir`` already names one, so pairing it with ``--runner-id`` is refused
    rather than silently resolved; absent it, ``--runner-id`` is required."""
    if runtime_dir:
        if runner_id is not None:
            raise click.UsageError("--runner-id is redundant with --runner-dir, which already names one — drop one")
        try:
            return resolve_runner_id(Path(runtime_dir))
        except RuntimeConfigError as exc:
            raise click.ClickException(str(exc)) from exc
    if not runner_id:
        raise click.UsageError("--runner-id is required when --runner-dir is not given — no runtime to read it from")
    return runner_id


#: Where ``--tenant`` leaves its value for :func:`_seed_service` — on the click context,
#: so the option rides every verb that writes a hub store without each one threading it.
_TENANT_META_KEY = "blizzard_mock.mock_data.tenant"


def _remember_tenant(ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is not None:
        ctx.meta[_TENANT_META_KEY] = value
    return value


_tenant_option = click.option(
    "--tenant",
    "tenant",
    default=None,
    expose_value=False,
    callback=_remember_tenant,
    metavar="TENANT_ID",
    help="The tenant (by id) a tenanted hub store's rows land in. Default: the store's only tenant.",
)


def _named_tenant() -> str | None:
    """The ``--tenant`` the invoked verb was given, if any."""
    ctx = click.get_current_context(silent=True)
    value = ctx.meta.get(_TENANT_META_KEY) if ctx is not None else None
    return str(value) if value is not None else None


def _seed_service(url: str, runner: str | None = None) -> SeedService:
    return SeedService(ReflectedStore(create_seed_engine(url), tenant=_named_tenant(), runner=runner))


def _dir_seed_service(store: str, url: str | None, runtime_dir: str | None) -> SeedService:
    """The service for ``--store``/``--url``/``--dir``. A runner store named by ``--dir`` stamps its
    rows with the host file's ``[[runner]] id``; one named by ``--url`` with its identity row's."""
    resolved = _resolve_url(store, url, runtime_dir)
    if store != RUNNER or not runtime_dir:
        return _seed_service(resolved)
    try:
        return _seed_service(resolved, runner=resolve_runner_id(Path(runtime_dir)))
    except RuntimeConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _create_fleet_engine(label: str, url: str) -> Engine:
    """Construct ``scenario fleet``'s ``label`` store engine — zero I/O, so a malformed
    DSN is refused without touching either store. Split from
    :func:`_connect_fleet_store` so both engines build before either connects."""
    try:
        return create_seed_engine(url)
    except SQLAlchemyError as exc:
        raise click.ClickException(f"cannot open the {label} store at {url!r}: {exc}") from exc


def _connect_fleet_store(
    label: str, url: str, engine: Engine, *, tenant: str | None = None, runner: str | None = None
) -> SeedService:
    """Open one real connection against ``label``'s already-constructed engine, before
    either store is written. An unreachable target (``sqlalchemy.exc.OperationalError``,
    raised on first connect — e.g. a sqlite path whose parent directory doesn't exist)
    is refused here as a plain ``ClickException`` rather than surfacing later as a raw
    traceback with an ambiguous "which half landed" state."""
    try:
        with engine.connect():
            pass
    except SQLAlchemyError as exc:
        raise click.ClickException(f"cannot open the {label} store at {url!r}: {exc}") from exc
    return SeedService(ReflectedStore(engine, tenant=tenant, runner=runner))


def _has_action_column(service: SeedService) -> bool:
    """Whether the store's ``graph_nodes`` names a hub node's action — the seeded graph's shape follows it."""
    return service.has_column("graph_nodes", ACTION_COLUMN)


def _resolve_graph(service: SeedService, name: str | None, clock: Clock, rng: random.Random) -> GraphContext:
    """Reuse the newest matching graph or mint one for an empty store."""
    existing = service.query("graphs", {"name": name} if name else None)
    if existing:
        graph_row = max(existing, key=lambda row: str(require_column(row, "created_at", table="graphs")))
        node_rows = service.query("graph_nodes", {"graph_id": require_column(graph_row, "graph_id", table="graphs")})
        return hydrate_graph_context(graph_row, node_rows)
    minted = compose_graph(name or DEFAULT_GRAPH_NAME, clock, rng, has_action_column=_has_action_column(service))
    service.seed(minted.rows)
    return minted.context


def _parse_work_ref(raw: str) -> tuple[str, str]:
    source, sep, ref = raw.partition("#")
    if not sep:
        raise click.UsageError(f"--work-ref {raw!r} is not SOURCE#REF")
    return source, ref


def _resolve_node_id_from_newest_transition(service: SeedService, chunk_id: str) -> str | None:
    """The node id a chunk's newest ``transitions`` row names — ``to_node_id``, or
    ``from_node_id`` when that lands on the reserved terminal marker. ``None`` when
    the chunk carries no transitions. Both usage and artifact defaults read through
    here, so a ``done`` chunk's ``--node`` default agrees between the two verbs."""
    transitions = service.query("transitions", {"chunk_id": chunk_id})
    if not transitions:
        return None
    newest = max(transitions, key=lambda row: str(require_column(row, "recorded_at", table="transitions")))
    landed_on = str(require_column(newest, "to_node_id", table="transitions"))
    if service.query("graph_nodes", {"node_id": landed_on}):
        return landed_on
    left_from = newest.get("from_node_id")
    return str(left_from) if left_from is not None else None


def _resolve_usage_defaults(
    service: SeedService, chunk_id: str, *, node_name: str | None, epoch: int | None, runner_id: str | None
) -> tuple[str, int, str]:
    """Resolve ``create usage``'s ``--node``/``--epoch``/``--runner-id`` from
    ``chunk_id``'s seeded rows when omitted: epoch and runner id from the newest
    ``lease_facts``, node from :func:`_resolve_node_id_from_newest_transition`.
    ``--node`` is refused when not derivable."""
    resolved_epoch = epoch
    resolved_runner = runner_id
    if resolved_epoch is None or resolved_runner is None:
        leases = service.query("lease_facts", {"chunk_id": chunk_id})
        if leases:
            newest = max(leases, key=lambda row: str(require_column(row, "minted_at", table="lease_facts")))
            resolved_epoch = (
                resolved_epoch
                if resolved_epoch is not None
                else int(cast("SupportsInt | str", require_column(newest, "epoch", table="lease_facts")))
            )
            resolved_runner = (
                resolved_runner
                if resolved_runner is not None
                else str(require_column(newest, "runner_id", table="lease_facts"))
            )
    resolved_epoch = resolved_epoch if resolved_epoch is not None else 1
    resolved_runner = resolved_runner if resolved_runner is not None else SEED_RUNNER_ID

    resolved_node = node_name
    if resolved_node is None:
        resolved_node = _resolve_node_id_from_newest_transition(service, chunk_id)
    if resolved_node is None:
        raise click.UsageError(
            f"--node not given and chunk {chunk_id!r} has no transitions to derive one from — pass --node explicitly"
        )
    return resolved_node, resolved_epoch, resolved_runner


def _next_artifact_seq(service: SeedService, chunk_id: str) -> int:
    """Read the chunk's next artifact sequence without burdening the composer."""
    existing = service.query("artifacts", {"chunk_id": chunk_id})
    return (
        max(
            (int(cast("SupportsInt | str", require_column(row, "seq", table="artifacts"))) for row in existing),
            default=0,
        )
        + 1
    )


def _resolve_artifact_defaults(
    service: SeedService, chunk_id: str, *, node_name: str | None, epoch: int | None
) -> tuple[str, str, int]:
    """Resolve ``create artifact``/``create decision``'s ``--node`` name and ``--epoch`` against
    ``chunk_id``'s already-seeded rows — a store read the composition root does,
    never the composer (``bzh:dependency-injection``). Omitted, they default off
    the chunk's newest transition and lease, per the README's verb entry.
    """
    chunks = service.query("chunks", {"chunk_id": chunk_id})
    if not chunks:
        raise click.UsageError(f"chunk {chunk_id!r} does not exist — pass --chunk naming an already-seeded chunk")

    if node_name is not None:
        graph_id = require_column(chunks[0], "graph_id", table="chunks")
        node_rows = service.query("graph_nodes", {"graph_id": graph_id, "name": node_name})
        if not node_rows:
            raise click.UsageError(f"--node {node_name!r} is not a node of chunk {chunk_id!r}'s graph")
        resolved_node_id = str(require_column(node_rows[0], "node_id", table="graph_nodes"))
        resolved_node_name = node_name
    else:
        landed_on = _resolve_node_id_from_newest_transition(service, chunk_id)
        if landed_on is None:
            raise click.UsageError(
                f"--node not given and chunk {chunk_id!r} has no transitions to derive one from — "
                "pass --node explicitly"
            )
        node_rows = service.query("graph_nodes", {"node_id": landed_on})
        if not node_rows:
            raise click.UsageError(
                f"chunk {chunk_id!r}'s newest transition lands on {landed_on!r}, which is no node of its graph — "
                "pass --node explicitly"
            )
        resolved_node_id = str(require_column(node_rows[0], "node_id", table="graph_nodes"))
        resolved_node_name = str(require_column(node_rows[0], "name", table="graph_nodes"))

    resolved_epoch = epoch
    if resolved_epoch is None:
        leases = service.query("lease_facts", {"chunk_id": chunk_id})
        if leases:
            newest = max(leases, key=lambda row: str(require_column(row, "minted_at", table="lease_facts")))
            resolved_epoch = int(cast("SupportsInt | str", require_column(newest, "epoch", table="lease_facts")))
    resolved_epoch = resolved_epoch if resolved_epoch is not None else 1
    return resolved_node_id, resolved_node_name, resolved_epoch


def _resolve_event_runner_id(
    service: SeedService, *, kind: str, chunk_id: str | None, runner_id: str | None
) -> str | None:
    """Default to the chunk's newest lease, else the seed runner — or, for a hub-level
    ``kind`` naming no chunk, no runner at all: the hub's own occurrence.

    An explicit empty string selects a hub-authored row (null runner_id)."""
    if runner_id == "":
        return None
    if runner_id is not None:
        return runner_id
    if chunk_id is not None:
        leases = service.query("lease_facts", {"chunk_id": chunk_id})
        if leases:
            newest = max(leases, key=lambda row: str(require_column(row, "minted_at", table="lease_facts")))
            return str(require_column(newest, "runner_id", table="lease_facts"))
    if is_hub_event_kind(kind) and chunk_id is None:
        return None
    return _DEFAULT_EVENT_RUNNER_ID


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="blizzard-mock")
def cli() -> None:
    """Seed, reset, and fixture the hub/runner stores for repeatable test cases.

    Operates on domain models, not raw tables, and reflects the live store's
    schema so it never imports ``blizzard``.
    """


_URL_HELP = "Store URL (sqlite path or postgres DSN). Defaults to $DATABASE_URL."
_DIR_HELP = (
    "A hub or host runtime dir — reads its blizzard-hub.toml/blizzard-host.toml `db_url` (sugar for --url); "
    "a host dir also pins runner rows to its [[runner]] id and must already hold its data/host.db."
)


@cli.command()
@click.option("--env", "env", default=None, help="Feature environment to reset whole: hub, forge, origins, runner.")
@click.option("--store", "store", type=_STORE_CHOICES, default=None, help="Which store to reset (labels the target).")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.pass_context
def reset(ctx: click.Context, env: str | None, store: str | None, url: str | None, runtime_dir: str | None) -> None:
    """Return an environment or one store to a known-clean state.

    --env NAME resets a feature environment to what a fresh `up` gives it, and
    re-joins its runner: see the fixture spec's Reset. Exits 0 done, 2 refused
    before any write, 3 done with env-shell records unreconciled, 4 a step failed
    (rerun to finish).

    --store hub|runner deletes one store's rows, FK-safe. A hub store with
    tenants keeps the global tables and each tenant's starting state: its row,
    counter, settings, default project and urgency, and their change history.
    Any other store is emptied whole."""
    if (env is None) == (store is None):
        raise click.UsageError("pass exactly one of --env or --store")
    if env is not None:
        given = [
            flag
            for name, flag in (("url", "--url"), ("runtime_dir", "--dir"))
            if ctx.get_parameter_source(name) is click.core.ParameterSource.COMMANDLINE
        ]
        if given:
            raise click.UsageError(f"{' and '.join(given)} name a store, which --env resolves itself — drop it")
        code = _reset_env(env, rerun="reset --env")
        if code:
            raise click.exceptions.Exit(code)
        return
    assert store is not None
    service = _seed_service(_resolve_url(store, url, runtime_dir))  # a reset stamps nothing
    boundary = hub_reset_boundary(hub_global_tables()) if store == HUB else CLEAR_EVERYTHING
    try:
        summary = service.reset(boundary)
    except SchemaDriftError as exc:
        raise click.ClickException(str(exc)) from exc
    kept = f"; kept {summary.tables_kept} table(s) whole" if summary.tables_kept else ""
    click.echo(
        f"reset {store} store: cleared {summary.rows_deleted} row(s) across {summary.table_count} table(s){kept}"
    )


def _reset_env(env: str, *, rerun: str) -> int:
    """Reset ``env`` and report it: 0 or 3. A reset that did not finish exits here, a failed one naming ``rerun``."""
    from .internal.env_reset import EnvResetFailure, reset_env
    from .internal.fixture_application import workspace_root

    try:
        code = reset_env(env, workspace_root(Path.cwd()))
    except EnvResetFailure as exc:
        advice = f"; rerun {rerun} to finish" if exc.code == 4 else ""
        click.echo(f"Error: {exc}{advice}", err=True)
        raise click.exceptions.Exit(exc.code) from None
    except ValueError as exc:
        click.echo(f"Error: refused: {exc}", err=True)
        raise click.exceptions.Exit(2) from None
    click.echo(f"reset env {env}" + ("; some env-shell records unreconciled" if code == 3 else ""))
    return code


@cli.command()
@click.option("--env", "env", required=True, help="Feature environment to rebuild as the starter world.")
def starter(env: str) -> None:
    """Reset a feature environment, then apply the starter world to it.

    Runs `reset --env`, then `fixture apply` of the checkout's fixtures/starter/.
    The env's hub, forge, and runner must be up. Exits with the reset's code when
    it does not finish, else with the apply's: 0 done, 2 refused, 3 done with
    records unreconciled, 4 failed (rerun to finish)."""
    from .internal.env_reset import STARTER_LIBRARY

    reset_code = _reset_env(env, rerun="starter")
    _fixture_run((STARTER_LIBRARY,), env, "", "text", None, apply=True, rerun="starter")
    if reset_code:
        raise click.exceptions.Exit(reset_code)


@cli.group()
def create() -> None:
    """Create one domain-model instance — a subcommand per concept.

    Not a raw table name: each subcommand lands one board-concept fact set
    onto an already-seeded chunk or runner.
    """


@create.command("runner")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--runner-id", "runner_id", default=SEED_RUNNER_ID, help="The runner's hub-minted id.")
@click.option("--name", "name", default=SEED_RUNNER_NAME, help="The runner's display name — not unique.")
@click.option("--workspace-id", "workspace_id", default=None, help="The workspace binding (default: workspace-seed).")
@click.option(
    "--never-connected",
    is_flag=True,
    default=False,
    help="Added but never registered — no workspace binding, first registration, or last contact.",
)
@click.option("--paused", is_flag=True, default=False, help="Also land a pause fact.")
@click.option(
    "--subscription",
    "subscriptions",
    type=(str, str, str),
    multiple=True,
    metavar="SLUG NAME PROVIDER",
    help="Declare one subscription in the roster; repeatable. Omitted, the roster stores NULL.",
)
@click.option(
    "--sample",
    "samples",
    type=(str, int),
    multiple=True,
    metavar="SLUG AGE_SECONDS",
    help="Land a runner_external_usage row for SLUG, sampled AGE_SECONDS ago; repeatable.",
)
@click.option(
    "--miss",
    "misses",
    type=(str, int, str),
    multiple=True,
    metavar="SLUG AGE_SECONDS REASON",
    help="Land a runner_external_usage_misses row for SLUG, missed AGE_SECONDS ago, with REASON; repeatable.",
)
@click.option(
    "--declare-empty-roster",
    is_flag=True,
    default=False,
    help="Declare a roster of zero subscriptions ('[]'), distinct from omitting --subscription entirely (NULL).",
)
@_tenant_option
def create_runner(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    runner_id: str,
    name: str,
    workspace_id: str | None,
    never_connected: bool,
    paused: bool,
    subscriptions: tuple[tuple[str, str, str], ...],
    samples: tuple[tuple[str, int], ...],
    misses: tuple[tuple[str, int, str], ...],
    declare_empty_roster: bool,
) -> None:
    """Seed one runner the hub added into its fleet registry — registered unless ``--never-connected``.

    With ``--paused``, also lands a pause fact. ``--subscription`` declares the roster
    on the same row; ``--sample``/``--miss`` land per-slug usage rows at a chosen age.
    """
    if subscriptions and declare_empty_roster:
        raise click.UsageError("--declare-empty-roster is redundant with --subscription, which already declares one")
    if never_connected and workspace_id is not None:
        raise click.UsageError("--workspace-id contradicts --never-connected — a runner binds one when it registers")
    if never_connected and (subscriptions or declare_empty_roster):
        flag = "--subscription" if subscriptions else "--declare-empty-roster"
        raise click.UsageError(f"{flag} contradicts --never-connected — a runner declares its roster when it registers")
    _require_store("runner", store)
    service = _dir_seed_service(store, url, runtime_dir)
    now = SystemClock().now()
    names_by_slug = {slug: slug_name for slug, slug_name, _provider in subscriptions}
    declared_roster = compose_declared_roster(subscriptions) if subscriptions or declare_empty_roster else None
    rows = [
        compose_runner_registration(
            runner_id=runner_id,
            name=name,
            added_at=now,
            workspace_id=None if never_connected else (workspace_id or "workspace-seed"),
            subscriptions=declared_roster,
        )
    ]
    if paused:
        rows.append(
            FactRow(
                table="runner_pause_facts",
                values={"runner_id": runner_id, "paused": True, "set_at": now, "set_by": "mock-data"},
            )
        )
    for slug, age_seconds in samples:
        rows.append(
            compose_subscription_sample(
                runner_id=runner_id,
                slug=slug,
                name=names_by_slug.get(slug, slug),
                sampled_at=now - timedelta(seconds=age_seconds),
            )
        )
    for slug, age_seconds, reason in misses:
        rows.append(
            compose_subscription_miss(
                runner_id=runner_id,
                slug=slug,
                name=names_by_slug.get(slug, slug),
                missed_at=now - timedelta(seconds=age_seconds),
                reason=reason,
            )
        )
    try:
        service.seed(rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    connection = ", never connected" if never_connected else ""
    click.echo(f"created runner {runner_id!r} named {name!r} in the hub store (paused={paused}{connection})")


@create.command("graph")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--name", "name", default=DEFAULT_GRAPH_NAME, help="The graph's name.")
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_graph(store: str, url: str | None, runtime_dir: str | None, name: str, seed: int | None) -> None:
    """Mint a synthetic workflow graph — a ``build`` node into a ``deliver`` node.

    Always mints a fresh ``graph_id``, even when ``--name`` repeats an
    existing name. Prints the minted graph id, alone, on stdout.
    """
    _require_store("graph", store)
    service = _dir_seed_service(store, url, runtime_dir)
    minted = compose_graph(name, _seeded_clock(seed), seeded_rng(seed), has_action_column=_has_action_column(service))
    try:
        service.seed(minted.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(minted.context.graph_id)


@create.command("chunk")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--status", "status", type=_STATUS_CHOICES, required=True, help="The chunk's derived status.")
@click.option(
    "--graph", "graph_name", default=None, help="Reuse an existing minted graph by this name, or mint one under it."
)
@click.option(
    "--node",
    "node_name",
    default=None,
    help="The graph node the chunk's transition lands on (--status done: the node it lands from).",
)
@click.option("--work-ref", "work_refs", multiple=True, metavar="SOURCE#REF", help="A work ref to attach — repeatable.")
@click.option("--runner-id", "runner_id", default=SEED_RUNNER_ID, help="The runner id attributed to the chunk's facts.")
@click.option("--epoch", "epoch", type=int, default=1, help="The fencing epoch attributed to the chunk's facts.")
@click.option("--chunk-id", "chunk_id", default=None, help="Override the minted chunk id.")
@click.option(
    "--escalation-cause",
    "escalation_cause",
    type=click.Choice(ESCALATION_CAUSES),
    default=None,
    help="--status needs_human only: the cause its escalation records (unset: not recorded).",
)
@click.option(
    "--escalation-detail",
    "escalation_detail",
    default=None,
    help="--status needs_human only: the one-line detail its escalation records (unset: not recorded).",
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_chunk(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    status: str,
    graph_name: str | None,
    node_name: str | None,
    work_refs: tuple[str, ...],
    runner_id: str,
    epoch: int,
    chunk_id: str | None,
    escalation_cause: str | None,
    escalation_detail: str | None,
    seed: int | None,
) -> None:
    """Compose and write one chunk's fact rows so it derives ``--status``.

    Never a status column (``bzh:facts-not-status``). Auto-mints a synthetic
    graph when the store holds none; prints the minted chunk id on stdout.
    """
    _require_store("chunk", store)
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        graph = _resolve_graph(service, graph_name, clock, rng)
        refs = [_parse_work_ref(raw) for raw in work_refs]
        seeded = compose_chunk(
            status=status,
            graph=graph,
            clock=clock,
            rng=rng,
            chunk_id=chunk_id,
            node_name=node_name,
            work_refs=refs,
            runner_id=runner_id,
            epoch=epoch,
            escalation_cause=escalation_cause,
            escalation_detail=escalation_detail,
        )
        service.seed(seeded.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(seeded.chunk_id)


@create.command("artifact")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk this artifact is produced on.")
@click.option("--name", "name", required=True, help="The artifact's name (the {artifact-name} store-key component).")
@click.option("--kind", "kind", type=_ARTIFACT_KIND_CHOICES, required=True, help="git_commit | asset.")
@click.option("--repo", "repo", default=None, help="The repo slug (git_commit only, required for that kind).")
@click.option("--forge", "forge", default=None, help="The declared forge origin (git_commit only, optional).")
@click.option(
    "--branch", "branch", default=None, help="The pushed branch name (git_commit only, required for that kind)."
)
@click.option(
    "--commit", "commit", default=None, help="The pinned commit hash (git_commit only, required for that kind)."
)
@click.option("--content", "content", default=None, help="The asset's raw content, verbatim (asset only).")
@click.option(
    "--content-size",
    "content_size",
    type=int,
    default=None,
    help="Generate asset content of this many characters instead of --content (asset only).",
)
@click.option(
    "--node",
    "node_name",
    default=None,
    help="The graph node name this artifact is produced on (default: the chunk's newest transition target).",
)
@click.option(
    "--epoch", "epoch", type=int, default=None, help="The fencing epoch attributed (default: the chunk's newest lease)."
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_artifact(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    name: str,
    kind: str,
    repo: str | None,
    forge: str | None,
    branch: str | None,
    commit: str | None,
    content: str | None,
    content_size: int | None,
    node_name: str | None,
    epoch: int | None,
    seed: int | None,
) -> None:
    """Land an artifact on a seeded node-step and print its minted id.

    ``--kind`` constrains the accepted payload flags (README)."""
    _require_store("artifact", store)
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        resolved_node_id, resolved_node_name, resolved_epoch = _resolve_artifact_defaults(
            service, chunk_id, node_name=node_name, epoch=epoch
        )
        row = compose_artifact(
            chunk_id=chunk_id,
            node_id=resolved_node_id,
            node_name=resolved_node_name,
            epoch=resolved_epoch,
            name=name,
            kind=kind,
            seq=_next_artifact_seq(service, chunk_id),
            clock=clock,
            rng=rng,
            repo=repo,
            forge=forge,
            branch=branch,
            commit=commit,
            content=content,
            content_size=content_size,
        )
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(row.values["artifact_id"])


@create.command("usage")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk this usage fact is attributed to.")
@click.option("--kind", "kind", type=_USAGE_KIND_CHOICES, required=True, help="The harness invocation kind.")
@click.option("--model", "model", required=True, help="The model name.")
@click.option("--input-tokens", "input_tokens", type=int, required=True, help="Input tokens.")
@click.option("--output-tokens", "output_tokens", type=int, default=0, help="Output tokens.")
@click.option("--cache-read-tokens", "cache_read_tokens", type=int, default=0, help="Cache-read tokens.")
@click.option("--cache-create-tokens", "cache_create_tokens", type=int, default=0, help="Cache-create tokens.")
@click.option("--cost-usd", "cost_usd", type=float, default=None, help="The invocation's cost, in USD.")
@click.option(
    "--no-cost",
    "no_cost",
    is_flag=True,
    default=False,
    help="No cost envelope for this invocation — lands a genuine SQL NULL cost_usd, never 0.0.",
)
@click.option(
    "--estimated-cost-usd",
    "estimated_cost_usd",
    type=float,
    default=None,
    help="The invocation's estimated cost, in USD. Omitted, lands a genuine SQL NULL estimated_cost_usd, never 0.0.",
)
@click.option(
    "--node", "node_name", default=None, help="The node id attributed (default: the chunk's newest transition target)."
)
@click.option(
    "--epoch", "epoch", type=int, default=None, help="The fencing epoch attributed (default: the chunk's newest lease)."
)
@click.option(
    "--runner-id",
    "runner_id",
    default=None,
    help="The reporting runner id (hub store only; default: the chunk's newest lease).",
)
@click.option(
    "--lease-id",
    "lease_id",
    default=None,
    help="The runner-store lease this invocation ran under (runner store only — usage_facts "
    "there is keyed by lease_id, not runner_id).",
)
@click.option(
    "--generation",
    "generation",
    type=int,
    default=None,
    help="This lease's spawn ordinal (runner store only; default 1).",
)
@_tenant_option
def create_usage(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    kind: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_create_tokens: int,
    cost_usd: float | None,
    no_cost: bool,
    estimated_cost_usd: float | None,
    node_name: str | None,
    epoch: int | None,
    runner_id: str | None,
    lease_id: str | None,
    generation: int | None,
) -> None:
    """Land one ``usage_facts`` row against an already-seeded chunk (hub) or lease
    (runner) — store-polymorphic. Exactly one of ``--cost-usd``/``--no-cost`` is
    required; ``--no-cost`` lands a genuine SQL NULL, never a fabricated ``0.0``."""
    _require_store("usage", store)
    if cost_usd is not None and no_cost:
        raise click.UsageError("--cost-usd and --no-cost are mutually exclusive")
    if cost_usd is None and not no_cost:
        raise click.UsageError("pass exactly one of --cost-usd or --no-cost")
    service = _dir_seed_service(store, url, runtime_dir)

    if store == "runner":
        if runner_id is not None:
            raise click.UsageError(
                "--runner-id has no column on the runner store's usage_facts (--store runner) — "
                "it is keyed by --lease-id instead"
            )
        if node_name is None:
            raise click.UsageError("--node is required for --store runner — no defaulting source exists there")
        if epoch is None:
            raise click.UsageError("--epoch is required for --store runner — no defaulting source exists there")
        if lease_id is None:
            raise click.UsageError("--lease-id is required for --store runner")
        try:
            row = compose_runner_usage(
                lease_id=lease_id,
                chunk_id=chunk_id,
                node_id=node_name,
                epoch=epoch,
                generation=generation if generation is not None else 1,
                kind=kind,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_create_tokens=cache_create_tokens,
                cost_usd=None if no_cost else cost_usd,
                estimated_cost_usd=estimated_cost_usd,
                recorded_at=SystemClock().now(),
            )
            service.seed([row])
        except _COMPOSITION_ERRORS as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(
            f"created usage fact for lease {lease_id!r} (kind={kind}, cost_usd={row.values['cost_usd']!r}, "
            f"estimated_cost_usd={row.values['estimated_cost_usd']!r}) in the runner store"
        )
        return

    if lease_id is not None:
        raise click.UsageError("--lease-id has no column on the hub's usage_facts (--store hub)")
    if generation is not None:
        raise click.UsageError("--generation has no column on the hub's usage_facts (--store hub)")
    try:
        resolved_node, resolved_epoch, resolved_runner = _resolve_usage_defaults(
            service, chunk_id, node_name=node_name, epoch=epoch, runner_id=runner_id
        )
        row = compose_usage(
            chunk_id=chunk_id,
            node_id=resolved_node,
            epoch=resolved_epoch,
            runner_id=resolved_runner,
            kind=kind,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_create_tokens=cache_create_tokens,
            cost_usd=None if no_cost else cost_usd,
            estimated_cost_usd=estimated_cost_usd,
            recorded_at=SystemClock().now(),
        )
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"created usage fact for chunk {chunk_id!r} (kind={kind}, cost_usd={row.values['cost_usd']!r}, "
        f"estimated_cost_usd={row.values['estimated_cost_usd']!r})"
    )


@create.command("lease")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk to lease.")
@click.option(
    "--runner-id",
    "runner_id",
    default=None,
    help="The runner minting the lease (hub store only, and required there — a runner store's leases are all its own).",
)
@click.option("--epoch", "epoch", type=int, default=1, help="The fencing epoch.")
@click.option(
    "--node",
    "node_name",
    default=None,
    help="The node name (runner store only; lease_context.node_id/node_name — the hub's "
    "lease_facts has no node column at all).",
)
@click.option(
    "--graph-id", "graph_id", default=None, help="The graph id attributed (runner store only; lease_context.graph_id)."
)
@click.option(
    "--retries-max",
    "retries_max",
    type=int,
    default=None,
    help="The node's retry budget (runner store only; lease_context.retries_max, default 3).",
)
@click.option(
    "--seed",
    "seed",
    type=int,
    default=None,
    help="Seed id-minting and pin the clock for byte-identical runs (runner store only — the "
    "hub's lease_facts mints no id of its own).",
)
@_tenant_option
def create_lease(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    runner_id: str | None,
    epoch: int,
    node_name: str | None,
    graph_id: str | None,
    retries_max: int | None,
    seed: int | None,
) -> None:
    """Land one lease against an already-seeded chunk — store-polymorphic. Hub: one
    ``lease_facts`` row plus, when the epoch is still unowned, its ``epoch_owners`` row —
    the shape ``create chunk --status running`` composes internally; an epoch another
    owner already holds is refused. Runner: one ``leases`` row plus its ``lease_context`` sibling,
    always together (``domain/runner/lease_seed.py``)."""
    _require_store("lease", store)
    service = _dir_seed_service(store, url, runtime_dir)

    if store == "runner":
        if runner_id is not None:
            raise click.UsageError(
                "--runner-id has no column on the runner store's leases (--store runner) — every lease there "
                "is the store's own runner's; hub store only"
            )
        resolved_node = node_name if node_name is not None else "build"
        resolved_graph_id = graph_id if graph_id is not None else "graph-seed"
        resolved_retries_max = retries_max if retries_max is not None else 3
        clock = _seeded_clock(seed)
        rng = seeded_rng(seed)
        seeded = compose_runner_lease(
            chunk_id=chunk_id,
            epoch=epoch,
            graph_id=resolved_graph_id,
            node_id=resolved_node,
            node_name=resolved_node,
            retries_max=resolved_retries_max,
            created_at=clock.now(),
            clock=clock,
            rng=rng,
        )
        try:
            service.seed(seeded.rows)
        except _COMPOSITION_ERRORS as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"created lease {seeded.lease_id!r} for chunk {chunk_id!r} (epoch={epoch}) in the runner store")
        return

    for flag, value in (("--node", node_name), ("--graph-id", graph_id), ("--retries-max", retries_max)):
        if value is not None:
            raise click.UsageError(f"{flag} has no column on the hub's lease_facts (--store hub) — runner store only")
    if seed is not None:
        raise click.UsageError("--seed mints nothing on the hub's lease_facts (--store hub) — runner store only")
    if runner_id is None:
        raise click.UsageError("--runner-id is required with --store hub — lease_facts names the runner minting it")
    now = SystemClock().now()
    rows = [compose_lease_row(chunk_id=chunk_id, epoch=epoch, runner_id=runner_id, minted_at=now)]
    owner = compose_epoch_owner_row(chunk_id=chunk_id, epoch=epoch, runner_id=runner_id, recorded_at=now)
    owned = service.query("epoch_owners", {"chunk_id": chunk_id, "epoch": epoch})
    if not owned:
        rows.append(owner)
    elif owned[0].get("runner_id") != owner.values["runner_id"]:
        raise click.ClickException(
            f"epoch {epoch} of chunk {chunk_id!r} is already owned by "
            f"{owned[0].get('runner_id') or 'the hub'} — a lease there would be a displaced attempt's"
        )
    try:
        service.seed(rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"created lease for chunk {chunk_id!r} (epoch={epoch}, runner_id={runner_id!r})")


@create.command("escalation")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk to escalate.")
@click.option("--epoch", "epoch", type=int, default=1, help="The fencing epoch.")
@click.option(
    "--takeover-command",
    "takeover_command",
    default=None,
    help="Override the composed takeover command verbatim (overrides --cause's default either way).",
)
@click.option(
    "--wrapped-takeover-command",
    "wrapped_takeover_command",
    default=None,
    help="Override the composed wrapped (`blizzard runner takeover`) command verbatim. Left unset, a "
    "placeholder is synthesized regardless of --cause.",
)
@click.option(
    "--cause",
    "cause",
    type=_CAUSE_CHOICES,
    default=CAUSE_RETRIES,
    help="What parked the chunk — selects the default takeover-command wording (domain/hub/escalation_seed.py).",
)
@_tenant_option
def create_escalation(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    epoch: int,
    takeover_command: str | None,
    wrapped_takeover_command: str | None,
    cause: str,
) -> None:
    """Land one ``escalations`` row against an already-seeded chunk — ``needs_human``
    derives from an open (no later lease/requeue) escalation. Does **not** also write
    an ``event_log`` row (``domain/hub/event_seed.py``; see ``create event``'s docstring)."""
    _require_store("escalation", store)
    service = _dir_seed_service(store, url, runtime_dir)
    try:
        row = compose_escalation(
            chunk_id=chunk_id,
            epoch=epoch,
            recorded_at=SystemClock().now(),
            cause=cause,
            takeover_command=takeover_command,
            wrapped_takeover_command=wrapped_takeover_command,
        )
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"created a {cause!r}-cause escalation for chunk {chunk_id!r}")


@create.command("bounce")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk the bounce kicks back.")
@click.option("--epoch", "epoch", type=int, default=1, help="The bounced attempt's hub epoch.")
@click.option(
    "--cause",
    "cause",
    type=_BOUNCE_CAUSE_CHOICES,
    default=CAUSE_CONFLICT,
    help="Why the attempt was kicked back.",
)
@click.option(
    "--envelope",
    "envelope",
    default=None,
    help="The raw JSON-object kick-back payload, landed verbatim. Left unset, a minimal one naming the cause.",
)
@_tenant_option
def create_bounce(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    epoch: int,
    cause: str,
    envelope: str | None,
) -> None:
    """Land one ``chunk_bounces`` row against an already-seeded chunk
    (``domain/hub/bounce_seed.py``)."""
    _require_store("bounce", store)
    service = _dir_seed_service(store, url, runtime_dir)
    try:
        row = compose_bounce(
            chunk_id=chunk_id,
            epoch=epoch,
            recorded_at=SystemClock().now(),
            cause=cause,
            envelope=envelope,
        )
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"created a {cause!r}-cause bounce for chunk {chunk_id!r}")


@create.command("question")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk this question parks.")
@click.option("--text", "question_text", required=True, help="The question text.")
@click.option("--option", "options", multiple=True, help="An offered choice — repeatable.")
@click.option("--answer", "answer", default=None, help="Also land an answer (requires --answered-by).")
@click.option("--answered-by", "answered_by", default=None, help="Who answered (requires --answer).")
@click.option(
    "--delivered", "delivered", is_flag=True, default=False, help="Also land an answer delivery (requires --answer)."
)
@click.option(
    "--resumed",
    "resumed",
    is_flag=True,
    default=False,
    help="Confirm the full resumed trail landed (requires --delivered; lands no additional fact row).",
)
@click.option("--node", "node_name", default=None, help="The node id the worker parked at.")
@click.option("--runner-id", "runner_id", default=SEED_RUNNER_ID, help="The runner holding the parked session.")
@click.option("--epoch", "epoch", type=int, default=1, help="The parked lease's fencing epoch.")
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_question(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    question_text: str,
    options: tuple[str, ...],
    answer: str | None,
    answered_by: str | None,
    delivered: bool,
    resumed: bool,
    node_name: str | None,
    runner_id: str,
    epoch: int,
    seed: int | None,
) -> None:
    """Land one open-or-answered question trail against an already-seeded chunk.

    ``--answer``/``--answered-by`` also land a ``question_answers`` row;
    ``--delivered`` also lands an ``answer_deliveries`` row.
    """
    _require_store("question", store)
    if resumed and not delivered:
        raise click.UsageError("--resumed requires --delivered — there is no fact beyond delivery for a resume")
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        seeded = compose_question(
            chunk_id=chunk_id,
            clock=clock,
            rng=rng,
            question=question_text,
            options=list(options),
            node_id=node_name,
            runner_id=runner_id,
            epoch=epoch,
            answer=answer,
            answered_by=answered_by,
            delivered=delivered,
        )
        service.seed(seeded.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(seeded.question_id)


@create.command("decision")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk this decision parks.")
@click.option(
    "--node",
    "node_name",
    default=None,
    help="The gate node's name (default: the chunk's newest transition target).",
)
@click.option(
    "--choice",
    "raw_choices",
    multiple=True,
    required=True,
    help="A selectable outcome, NAME or NAME=DESCRIPTION — repeatable.",
)
@click.option(
    "--imposed-by-runner",
    "imposed_by_runner_id",
    default=None,
    help="The runner whose configuration imposed this gate (omit for a graph-declared gate).",
)
@click.option("--resolve", "resolved_choice", default=None, help="Also land a resolution picking this choice name.")
@click.option("--resolved-by", "resolved_by", default=None, help="Who resolved (requires --resolve).")
@click.option(
    "--epoch",
    "epoch",
    type=int,
    default=None,
    help="The parked step's fencing epoch (default: the chunk's newest lease).",
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_decision(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    node_name: str | None,
    raw_choices: tuple[str, ...],
    imposed_by_runner_id: str | None,
    resolved_choice: str | None,
    resolved_by: str | None,
    epoch: int | None,
    seed: int | None,
) -> None:
    """Land one open-or-resolved gate decision against an already-seeded chunk.

    ``--resolve``/``--resolved-by`` also land a ``decision_resolutions`` row.
    """
    _require_store("decision", store)
    choices = [DecisionChoice(name, description) for name, _, description in (c.partition("=") for c in raw_choices)]
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        resolved_node_id, resolved_node_name, resolved_epoch = _resolve_artifact_defaults(
            service, chunk_id, node_name=node_name, epoch=epoch
        )
        seeded = compose_decision(
            chunk_id=chunk_id,
            node_id=resolved_node_id,
            node_name=resolved_node_name,
            clock=clock,
            rng=rng,
            choices=choices,
            epoch=resolved_epoch,
            imposed_by_runner_id=imposed_by_runner_id,
            resolved_choice=resolved_choice,
            resolved_by=resolved_by,
        )
        service.seed(seeded.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(seeded.decision_id)


@create.command("garden-proposal")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--routine", "routine_name", required=True, help="The routine this proposal is against.")
@click.option("--class", "class_", required=True, help="The gardening class this proposal is against.")
@click.option("--title", "title", default=None, help="Defaults to boilerplate derived from --routine/--class.")
@click.option("--body", "body", default=None, help="Defaults to boilerplate derived from --routine/--class.")
@click.option(
    "--created-at",
    "created_at_raw",
    default=None,
    help="ISO-8601 instant to land instead of now — e.g. to seed a proposal outside a query window.",
)
@click.option(
    "--closure",
    "closure",
    type=_GARDEN_PROPOSAL_CLOSURE_CHOICES,
    default=None,
    help="Also land a closure row of this kind. Left unset, the proposal lands open.",
)
@click.option(
    "--closed-by",
    "closed_by",
    default=None,
    help=f"Who closed it (requires --closure). Defaults to {GARDEN_PROPOSAL_DEFAULT_CLOSED_BY!r}.",
)
@click.option(
    "--work-ref",
    "work_ref_raw",
    metavar="SOURCE#REF",
    default=None,
    help="The minted item's pointer (requires --closure accepted-minted). Defaults to a synthetic one.",
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def create_garden_proposal(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    routine_name: str,
    class_: str,
    title: str | None,
    body: str | None,
    created_at_raw: str | None,
    closure: str | None,
    closed_by: str | None,
    work_ref_raw: str | None,
    seed: int | None,
) -> None:
    """Land one open-or-closed ``garden_proposals`` row — no already-seeded chunk or
    routine required, since ``--routine`` is a plain string column, not a foreign key.

    ``--closure`` also lands one ``garden_proposal_closures`` row.
    """
    _require_store("garden-proposal", store)
    if closed_by is not None and closure is None:
        raise click.UsageError("--closed-by requires --closure — there is no closure row to attribute it to")
    if work_ref_raw is not None and closure != CLOSURE_ACCEPTED_MINTED:
        raise click.UsageError("--work-ref requires --closure accepted-minted — no other closure lands a pointer")
    work_ref = _parse_work_ref(work_ref_raw) if work_ref_raw is not None else None
    created_at = None
    if created_at_raw is not None:
        try:
            created_at = datetime.fromisoformat(created_at_raw)
        except ValueError as exc:
            raise click.UsageError(f"--created-at {created_at_raw!r} is not ISO-8601") from exc
        created_at = created_at.astimezone(UTC) if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        seeded = compose_garden_proposal(
            clock=clock,
            rng=rng,
            routine_name=routine_name,
            class_=class_,
            title=title,
            body=body,
            created_at=created_at,
            closure=closure,
            closed_by=closed_by if closed_by is not None else GARDEN_PROPOSAL_DEFAULT_CLOSED_BY,
            work_ref=work_ref,
        )
        service.seed(seeded.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(seeded.proposal_id)


@create.command("event")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--kind", "kind", required=True, help="The event's noun.verb name.")
@click.option("--severity", "severity", type=_SEVERITY_CHOICES, required=True, help="The event's severity.")
@click.option("--message", "message", required=True, help="The event's human-readable message.")
@click.option("--chunk", "chunk_id", default=None, help="The chunk this event concerns, if any.")
@click.option(
    "--runner-id",
    "runner_id",
    default=None,
    help="The reporting runner (default: --chunk's newest lease, else the fixed seed runner's id, else none for a "
    "hub-level kind; '' for a hub-authored row).",
)
@click.option("--node", "node_name", default=None, help="The node name this event concerns, if any.")
@click.option("--detail", "detail", default=None, help="Opaque JSON text, round-tripped only — must parse as JSON.")
@_tenant_option
def create_event(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    kind: str,
    severity: str,
    message: str,
    chunk_id: str | None,
    runner_id: str | None,
    node_name: str | None,
    detail: str | None,
) -> None:
    """Land one ``event_log`` row — the operational event feed — or, for a hub-level kind
    naming no runner, chunk or node, one ``hub_event_log`` row, the hub's own occurrence.
    Independent of ``create escalation`` (``domain/hub/event_seed.py``)."""
    _require_store("event", store)
    service = _dir_seed_service(store, url, runtime_dir)
    try:
        resolved_runner_id = _resolve_event_runner_id(service, kind=kind, chunk_id=chunk_id, runner_id=runner_id)
        row = compose_event(
            kind=kind,
            severity=severity,
            message=message,
            runner_id=resolved_runner_id,
            chunk_id=chunk_id,
            node_name=node_name,
            detail=detail,
            recorded_at=SystemClock().now(),
        )
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"created event {kind!r} (severity={severity}) in {row.table}")


@create.command("runner-pause")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option(
    "--runner-id",
    "runner_id",
    default=None,
    help="The runner to pause (hub store only, and required there — a runner store's brake is its own runner's).",
)
@click.option(
    "--local", "local", is_flag=True, default=False, help="The runner's own local brake (runner_local_pause_facts)."
)
@click.option(
    "--fleet", "fleet", is_flag=True, default=False, help="The fleet's brake (runner_pause_facts) — no reason column."
)
@click.option(
    "--reason", "reason", default=None, help="Only valid with --local — runner_pause_facts has no reason column."
)
@_tenant_option
def create_runner_pause(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    runner_id: str | None,
    local: bool,
    fleet: bool,
    reason: str | None,
) -> None:
    """Land one pause fact, engaged — exactly one of ``--local``/``--fleet`` is
    required. ``--fleet --reason`` fails loud (``runner_pause_facts`` has no
    ``reason`` column) rather than silently dropping the reason. ``--store runner``
    lands into the runner's own ``local_pause_facts`` — the table the runner's own
    ``GET /api/runner``/panel actually read — rather than the hub's mirror of it;
    ``--fleet`` has no meaning there, since the runner store carries no fleet-brake
    mirror of its own."""
    _require_store("runner-pause", store)
    if local == fleet:
        raise click.UsageError("pass exactly one of --local or --fleet")
    if store == "runner" and fleet:
        raise click.UsageError("--fleet has no meaning against --store runner — pass --local")
    if store == "runner" and runner_id is not None:
        raise click.UsageError(
            "--runner-id has no column on the runner store's local_pause_facts (--store runner) — the brake "
            "there is the store's own runner's; hub store only"
        )
    if store == "hub" and runner_id is None:
        raise click.UsageError("--runner-id is required with --store hub — the pause fact names the runner it brakes")
    service = _dir_seed_service(store, url, runtime_dir)
    try:
        if runner_id is None:
            row = compose_local_pause(reason=reason, set_at=SystemClock().now())
        else:
            row = compose_runner_pause(runner_id=runner_id, local=local, reason=reason, set_at=SystemClock().now())
        service.seed([row])
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    subject = f"runner {runner_id!r}" if runner_id is not None else "the runner store's own runner"
    click.echo(f"created {'local' if local else 'fleet'} pause fact for {subject}")


@create.command("transcript-segment")
@click.option("--store", "store", type=_STORE_CHOICES, required=True, help="Which store to create into.")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option("--chunk", "chunk_id", required=True, help="The chunk this segment belongs to.")
@click.option("--node", "node_name", required=True, help="The node id attributed.")
@click.option("--lease-id", "lease_id", required=True, help="The lease this segment ships under.")
@click.option("--session-id", "session_id", required=True, help="The harness session this segment ships.")
@click.option(
    "--harness-id",
    "harness_id",
    default=CLAUDE_CODE_HARNESS_ID,
    show_default=True,
    help="The harness that owns --session-id.",
)
@click.option("--epoch", "epoch", type=int, default=1, help="The fencing epoch.")
@click.option("--generation", "generation", type=int, default=1, help="This lease's spawn ordinal.")
@click.option("--cursor", "cursor", default=None, help="Opaque resume position; unset means unread from the start.")
@click.option("--shipped-bytes", "shipped_bytes", type=int, default=0, help="Bytes shipped so far.")
@click.option("--shipped-turns", "shipped_turns", type=int, default=0, help="Turns shipped so far.")
@click.option("--normalizer-version", "normalizer_version", default="mock-1", help="The normalizer version stamp.")
@click.option("--harness-version", "harness_version", default=None, help="The harness version, if known.")
@click.option(
    "--finalized", "finalized", is_flag=True, default=False, help="Also stamp this segment closed (finalized_at)."
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
def create_transcript_segment(
    store: str,
    url: str | None,
    runtime_dir: str | None,
    chunk_id: str,
    node_name: str,
    lease_id: str,
    session_id: str,
    harness_id: str,
    epoch: int,
    generation: int,
    cursor: str | None,
    shipped_bytes: int,
    shipped_turns: int,
    normalizer_version: str,
    harness_version: str | None,
    finalized: bool,
    seed: int | None,
) -> None:
    """Land one ``transcript_segments`` row against an already-seeded lease —
    runner-only, no hub counterpart (``domain/runner/transcript_segment_seed.py``).
    Prints the minted segment id, alone, on stdout."""
    _require_store("transcript-segment", store)
    service = _dir_seed_service(store, url, runtime_dir)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    now = clock.now()
    row = compose_transcript_segment(
        chunk_id=chunk_id,
        node_id=node_name,
        epoch=epoch,
        generation=generation,
        lease_id=lease_id,
        session_id=session_id,
        harness_id=harness_id,
        normalizer_version=normalizer_version,
        clock=clock,
        rng=rng,
        cursor=cursor,
        shipped_bytes=shipped_bytes,
        shipped_turns=shipped_turns,
        harness_version=harness_version,
        finalized_at=now if finalized else None,
        stamped_at=now,
    )
    rows = [row, compose_final_marker(row, created_at=now)] if finalized else [row]
    try:
        service.seed(rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(row.values["segment_id"])


@cli.group()
def scenario() -> None:
    """Compose a whole, consistent multi-concept world in one invocation.

    Where ``create``'s verbs each land one concept, ``scenario``'s verbs are
    pure composition on top of them — one command, one realistic board.
    """


@scenario.command("board")
@click.option("--url", "url", envvar="DATABASE_URL", default=None, help=_URL_HELP)
@click.option("--dir", "runtime_dir", default=None, help=_DIR_HELP)
@click.option(
    "--chunks", "chunks", type=int, default=DEFAULT_CHUNKS, show_default=True, help="How many chunks to seed."
)
@click.option(
    "--stress",
    "stress",
    is_flag=True,
    default=False,
    help="Also seed the narrow-viewport/overflow extremes (long runner identity, long node name, long artifact "
    "name, and a chunk carrying two extra question trails).",
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def scenario_board(url: str | None, runtime_dir: str | None, chunks: int, stress: bool, seed: int | None) -> None:
    """Seed one whole, ready-to-view board: a synthetic graph, ``--chunks``
    chunks spread across all nine derived statuses, a cost spread, an artifact
    spread, a ceiling-paused runner, a runner per chunk beside a same-name twin and a
    never-connected runner, and a mixed-severity event log. Always the hub store.
    Prints the store it wrote to and a census."""
    resolved_url = _resolve_url("hub", url, runtime_dir)
    service = _seed_service(resolved_url)
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)
    try:
        scenario_seed = compose_board_scenario(
            chunks=chunks, clock=clock, rng=rng, stress=stress, has_action_column=_has_action_column(service)
        )
        service.seed(scenario_seed.rows)
    except _COMPOSITION_ERRORS as exc:
        raise click.ClickException(str(exc)) from exc

    census = scenario_seed.census
    assert census is not None  # compose_board_scenario always returns one
    click.echo(f"scenario board seeded into the hub store: {resolved_url}")
    click.echo(f"graph: {scenario_seed.graph_id}")
    click.echo(f"chunks: {census.chunk_count}")
    for entry in census.chunk_entries:
        click.echo(f"  chunk {entry.chunk_id} status={entry.status}")
    click.echo(f"status census: {dict(sorted(census.status_counts.items()))}")
    click.echo(f"runners: {census.runner_count} (ceiling-paused: {census.ceiling_paused_runner_id!r})")
    click.echo(f"usage facts: {census.usage_fact_count} (cost-partial: {census.cost_partial_count})")
    click.echo(f"artifacts: {census.artifact_count}")
    click.echo(f"stress extras: {'included' if stress else 'not included'}")


@scenario.command("fleet")
@click.option("--hub-url", "hub_url", default=None, help="The hub store URL (sqlite path or postgres DSN).")
@click.option(
    "--hub-dir", "hub_dir", default=None, help="A hub runtime dir — reads its blizzard-hub.toml `db_url` (sugar)."
)
@click.option("--runner-url", "runner_url", default=None, help="The runner store URL (sqlite path or postgres DSN).")
@click.option(
    "--runner-dir",
    "runner_dir",
    default=None,
    help="A host runtime dir — reads its blizzard-host.toml `db_url` (sugar) and its [[runner]] id (the pinned "
    "runner).",
)
@click.option(
    "--runner-id",
    "runner_id",
    default=None,
    help="The pinned runner's hub-minted id — required with --runner-url; from --runner-dir's host file otherwise.",
)
@click.option(
    "--chunks", "chunks", type=int, default=DEFAULT_CHUNKS, show_default=True, help="How many chunks to seed."
)
@click.option("--stress", "stress", is_flag=True, default=False, help="Also seed the hub half's stress extremes.")
@click.option(
    "--escalation-reason",
    "escalation_reason",
    type=click.Choice(ESCALATION_REASONS),
    default=ESCALATED,
    show_default=True,
    help="The closure reason the runner half's needs_human lease closes under.",
)
@click.option(
    "--seed", "seed", type=int, default=None, help="Seed id-minting and pin the clock for byte-identical runs."
)
@_tenant_option
def scenario_fleet(
    hub_url: str | None,
    hub_dir: str | None,
    runner_url: str | None,
    runner_dir: str | None,
    runner_id: str | None,
    chunks: int,
    stress: bool,
    escalation_reason: str,
    seed: int | None,
) -> None:
    """Seed one coherent fleet: a scenario board in the hub store pinned to one runner's
    id, mirrored into that runner's store (``domain/runner/scenario_seed.py``).
    Both store targets are named explicitly; input-only refusals land before either
    store is written, and each write failure names which half had already landed.
    The flag-by-flag contract is ``mock_data/README.md``'s own."""
    resolved_hub_url = _resolve_fleet_url("hub", hub_url, hub_dir, url_flag="--hub-url", dir_flag="--hub-dir")
    resolved_runner_url = _resolve_fleet_url(
        "runner", runner_url, runner_dir, url_flag="--runner-url", dir_flag="--runner-dir"
    )
    pinned_runner_id = _resolve_fleet_runner_id(runner_id, runner_dir)

    # Input-only, so it refuses ahead of compose_runner_fleet's own error.
    required_chunks = minimum_chunks_for_mirror()
    if chunks < required_chunks:
        raise click.UsageError(
            f"--chunks {chunks} is too small for the runner half's mirror — pass --chunks {required_chunks} or more"
        )

    # Both engines construct (zero I/O) before either connects, so a malformed
    # DSN on either side refuses before the other side is attempted.
    hub_engine = _create_fleet_engine("hub", resolved_hub_url)
    runner_engine = _create_fleet_engine("runner", resolved_runner_url)
    hub_service = _connect_fleet_store("hub", resolved_hub_url, hub_engine, tenant=_named_tenant())
    runner_service = _connect_fleet_store("runner", resolved_runner_url, runner_engine, runner=pinned_runner_id)

    # One Clock/Random pair across both halves, so --seed reproduces both.
    clock = _seeded_clock(seed)
    rng = seeded_rng(seed)

    try:
        # A live pinned runner re-registers itself every tick; reuse that row
        # rather than colliding on runner_registrations' PK.
        register_runner = not hub_service.query("runner_registrations", {"runner_id": pinned_runner_id})
        if register_runner and runner_dir:
            raise click.ClickException(
                f"the hub store holds no runner {pinned_runner_id!r}, the id {runner_dir}'s host file names;"
                " nothing landed. If it registered with another hub, pass that hub's store "
                "(--hub-url/--hub-dir). If this hub's data was reset, re-add it with "
                f"`blizzard runner init --allow-readd {runner_dir}`, let it register once, then re-run"
            )
        board = compose_board_scenario(
            chunks=chunks,
            clock=clock,
            rng=rng,
            stress=stress,
            runner_id=pinned_runner_id,
            register_runner=register_runner,
            has_action_column=_has_action_column(hub_service),
        )
        census = board.census
        assert census is not None  # compose_board_scenario always returns one
        fleet = compose_runner_fleet(
            census=census,
            graph_id=board.graph_id,
            clock=clock,
            rng=rng,
            escalation_reason=escalation_reason,
        )
    except (*_COMPOSITION_ERRORS, SQLAlchemyError) as exc:
        raise click.ClickException(f"nothing landed: {exc}") from exc

    # The brake lands before the hub half's ready chunks, closing the window a
    # live tick could otherwise claim them in.
    try:
        runner_service.seed(fleet.brake)
    except (*_COMPOSITION_ERRORS, SQLAlchemyError) as exc:
        raise click.ClickException(f"runner half's local pause not landed; hub half not attempted: {exc}") from exc

    try:
        hub_service.seed(board.rows)
    except (*_COMPOSITION_ERRORS, SQLAlchemyError) as exc:
        raise click.ClickException(
            f"runner half's local pause landed (brake engaged; a resume is owed); hub half not landed: {exc}"
        ) from exc
    click.echo(f"scenario fleet seeded the hub half into: {resolved_hub_url}")

    try:
        runner_service.seed(fleet.rows)
    except (*_COMPOSITION_ERRORS, SQLAlchemyError) as exc:
        raise click.ClickException(
            f"hub half landed; runner half's local pause landed but the rest of the runner half not landed: {exc}"
        ) from exc
    click.echo(f"scenario fleet seeded the runner half into: {resolved_runner_url}")

    click.echo(f"runner: {pinned_runner_id!r}")
    click.echo(f"graph: {board.graph_id}")
    click.echo(f"chunks: {census.chunk_count}")
    for entry in census.chunk_entries:
        click.echo(f"  chunk {entry.chunk_id} status={entry.status}")
    click.echo(f"status census: {dict(sorted(census.status_counts.items()))}")
    click.echo(f"stress extras: {'included' if stress else 'not included'}")


def _fixture_tenant_option(*, creates: bool) -> Callable[[Callable[..., None]], Callable[..., None]]:
    lookup = "The tenant (by name) to {verb}: found through the fixture ledger, then by name, "
    ending = "else created." if creates else "else planned as created, never created."
    return click.option(
        "--tenant",
        "tenant",
        default=None,
        metavar="NAME",
        help=lookup.format(verb="apply into" if creates else "plan against")
        + ending
        + " Default: the env's first tenant.",
    )


@cli.group()
def fixture() -> None:
    """Check and apply file-based fixture documents."""


@fixture.command("schema")
def fixture_schema() -> None:
    """Print the fixture authoring JSON Schema without selecting a target."""
    from .domain.fixture.schema import serialize_schema

    click.echo(serialize_schema(), nl=False)


@fixture.command("apply")
@click.argument("paths", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option("--env", "env", required=True, help="Feature environment to apply to.")
@click.option("--prefix", default="", help="Prefix fixture keys.")
@click.option("--seed", type=int, default=1, help="Generator seed.")
@click.option("--report", type=click.Choice(["text", "json"]), default="text")
@_fixture_tenant_option(creates=True)
def fixture_apply(paths: tuple[Path, ...], env: str, prefix: str, seed: int, report: str, tenant: str | None) -> None:
    """Apply fixture files to an environment."""
    _fixture_run(paths, env, prefix, report, tenant, seed=seed, apply=True)


@fixture.command("check")
@click.argument("paths", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option("--env", "env", required=True, help="Feature environment to inspect.")
@click.option("--prefix", default="", help="Prefix fixture keys.")
@click.option("--seed", type=int, default=1, help="Generator seed.")
@click.option("--report", type=click.Choice(["text", "json"]), default="text")
@_fixture_tenant_option(creates=False)
def fixture_check(paths: tuple[Path, ...], env: str, prefix: str, seed: int, report: str, tenant: str | None) -> None:
    """Plan fixture files against an environment without writing."""
    _fixture_run(paths, env, prefix, report, tenant, seed=seed, apply=False)


def _fixture_run(
    paths: tuple[Path, ...],
    env: str,
    prefix: str,
    report: str,
    tenant: str | None,
    *,
    seed: int = 1,
    apply: bool,
    rerun: str | None = None,
    elapsed: Callable[[], float] = time.monotonic,
) -> None:
    import json

    from .internal.fixture_application import (
        FixtureExit,
        apply_fixtures,
        check_fixtures,
        run_fixture_operation,
        workspace_root,
    )

    started = elapsed()
    try:
        workspace = workspace_root(Path.cwd())
        operation = apply_fixtures if apply else check_fixtures
        plan = run_fixture_operation(
            lambda p, e, w, x, t: operation(p, e, w, x, t, seed=seed), paths, env, workspace, prefix, tenant
        )
    except FixtureExit as exc:
        advice = f"; rerun {rerun} to finish" if rerun else ""
        if exc.code != 4:
            raise click.UsageError(f"{exc}{advice}") from None
        click.echo(f"Error: {exc}{advice}", err=True)
        raise click.exceptions.Exit(4) from None
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None
    created: dict[str, int] = {}
    unchanged: dict[str, int] = {}
    unreconciled = {(item.kind, item.key) for item in plan.intentions if item.action == "unreconciled"}
    for item in plan.intentions:
        written = item.action in {"create", "adopt-write"}
        counts = created if written else unchanged
        if item.action != "unreconciled" and (written or (item.kind, item.key) not in unreconciled):
            counts[item.kind] = counts.get(item.kind, 0) + 1
    differences = [
        {"kind": d.kind, "key": d.key, "field": d.field, "env": d.env, "fixture": d.fixture} for d in plan.differences
    ]
    result = {
        "created": created,
        "unchanged": unchanged,
        "unreconciled": differences,
        "seconds": round(elapsed() - started, 3),
    }
    if report == "json":
        click.echo(json.dumps(result, default=str))
    else:
        click.echo(f"{'Created' if apply else 'Prospective creates'}: {created}; unchanged/adopted: {unchanged}")
        for difference in differences:
            click.echo(
                f"Unreconciled {difference['kind']} {difference['key']}: {difference['field']} "
                f"(env={json.dumps(difference['env'])}, fixture={json.dumps(difference['fixture'])})"
            )
        click.echo(f"Seconds: {result['seconds']}")
    if differences:
        raise click.exceptions.Exit(3)
