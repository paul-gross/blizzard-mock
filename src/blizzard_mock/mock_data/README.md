# `blizzard_mock.mock_data` — mock-data CLI

## Contract

A CLI tool for setting up test cases repeatably. Its create, reset, and scenario verbs operate on hub or runner data
stores (sqlite or postgres); `starter` rebuilds a feature env as a whole world across hub, runner, forge, and git;
fixture application uses service APIs and direct store writes for people, invitations,
runners-kind hosts and runners, activity chunks with their landings and bounces, and historical garden proposals and
closures, forge batches for backlog labels and issues and activity pull requests, and the hub route for backlog work
items.

- It operates on **domain models, not raw tables** — an agent asks for "a chunk parked on a question," not for rows.
- File-based **fixtures** describe reusable shell, runners, codebase, backlog, graph, gardening, and activity state; the
  [fixture guide](../../../fixtures/guide.md) owns how to write and apply them.
- **Reset** returns a store to a known-clean state, so every test run starts from the same ground.

## Binary

`blizzard-mock-data` → `blizzard_mock.mock_data.cli:cli`. A click group with verbs `reset`, `create` (a group of its
own: `runner`, `graph`, `chunk`, `artifact`, `usage`, `lease`, `escalation`, `bounce`, `question`, `decision`,
`garden-proposal`, `event`, `runner-pause`, `transcript-segment`), `starter`, `scenario` (a group of its own: `board`,
`fleet`), and the `fixture` subgroup (`schema`, `check`, `apply`).

## State of this component

**Fourteen `create` verbs, `starter`, `scenario board`/`scenario fleet`, and the `fixture` verbs are live.** The
service tier seeds and cleans the real hub/runner stores.

Every `create` verb also takes `--store hub|runner` (required — omitting it is a `UsageError`; which store(s) serve a
concept is `domain/store_targets.py`'s own table, the single home of the refusal a store a concept doesn't live in
gives). `usage` and `lease` are the two concepts both stores carry today — `--store runner` selects a different
composer, whose flags differ where the runner schema differs; a flag the selected store has no column for is refused,
naming it. `transcript-segment` has no hub counterpart at all. Each store-targeting create, reset, or scenario verb
except `scenario fleet` resolves its target store as `--url <sqlite path|postgres dsn>` (or `$DATABASE_URL`), or as
`--dir <runtime dir>` — sugar that reads a hub or host runtime's `blizzard-hub.toml`/`blizzard-host.toml` `db_url`,
defaulting to its `data/hub.db`/`data/host.db` (`internal/runtime_config.py`; a host whose `data/host.db` does not exist
is refused, naming `blizzard runner migrate`, never created), and resolves to the same `--url` before the same code path
runs; only `--url` is spelled out per verb below. A runner store named by `--dir` also pins the rows it writes to the
host file's one `[[runner]] id`. `scenario fleet` names two stores at once and so takes none of those three — its own
entry below owns its flags.

Every verb that can write the hub store (each `create` verb but `transcript-segment`, and both `scenario` verbs) also
takes `--tenant <tenant_id>`, which no entry below repeats. It names, by id, the tenant a tenanted hub store's rows land
in and its lookups read; omitted, the store's only tenant. A store that holds several tenants and is given none is
refused with the list of its tenants, and so is a `--tenant` the store does not hold, or one named against a store with
no `tenants` table (a runner store, or a hub from before tenancy). For `scenario fleet` it applies to the hub half only.
The `fixture` verbs' own `--tenant` takes a tenant's name, not its id; the fixture guide owns it.

There is no `--project` option. A row whose table requires a `project_id` lands in the resolved tenant's only project,
read from the store's `projects` table; a tenant that holds several projects, or none, is refused with the list of its
projects (`id (slug: name)` each), since a row is never placed by guessing among them. A hub from before projects is
seeded as before.

- `reset --env <name>` — **implemented**. Returns a feature env to what a fresh `up` gives it and re-joins its runner,
  running the steps of the fixture spec's Reset
  (`winter-planning:/projects/fleet/work/advanced-mocking/spec/fixture-format.md`) in `internal/env_reset.py`. It
  resolves every target from `winter env --resolve`, so it takes no `--url` or `--dir`; exit codes are the fixture
  verbs' (0, 2, 3, 4).
- `reset --store hub|runner --url <sqlite|dsn>` — **implemented**. Reflects the live schema and deletes every row from
  every domain table in FK-safe order (children before parents), skipping Alembic's own `alembic_version` bookkeeping
  table — deleting its row would un-stamp the store's migration state without dropping a single table, so the *next*
  daemon boot would replay every migration from scratch and die on the first `CREATE TABLE` that already exists.
  Store-agnostic: it never depends on `blizzard`, so it works against whatever the daemon's Alembic tree migrated. The
  workhorse — every service scenario starts from a clean store. `--store hub` against a store with a `tenants` table
  keeps the tenant boundary, since nothing re-creates a tenant once its rows are gone: the global tables stay whole, and
  so does each tenant's starting state — its `tenants` row, its `work_item_sequence` row, its `tenant_settings` row, its
  `default`-slug project, the urgency its settings name as default (with that urgency's positions and lifecycle facts),
  and the `config_changes` rows of that project, urgency and settings (`domain/seeding.py`'s `hub_reset_boundary`).
  `tests/test_mock_data_hub_reset_against_real_hub.py` fails when a reset drops a row a real `blizzard-hub init` wrote;
  it does not see state that only creating a further tenant writes, such as its packaged graphs, which a reset deletes.
  The global list is the hub schema module's own `GLOBAL_TABLES` when `blizzard` is importable, else
  `HUB_GLOBAL_TABLES`, kept in step with it by hand and compared against it by `tests/test_wire_parity.py`. A boundary
  table the store lacks is skipped. A hub from before tenancy has no `tenants` table, so it is emptied whole, exactly as
  `--store runner` empties every table.
- `create runner --store hub [--runner-id R] [--name N] [--never-connected | --workspace-id W] [--paused] [--subscription SLUG NAME PROVIDER]... [--declare-empty-roster] [--sample SLUG AGE_SECONDS]... [--miss SLUG AGE_SECONDS REASON]...`
  — **implemented**. Seeds one runner the hub added into its fleet registry (`runner_registrations`,
  `domain/hub/runner_registration_seed.py`) under `--runner-id` — default the fixed `rn_` seed runner every verb's
  `--runner-id` defaults to, so a `create
  runner` and a later `create chunk` pair up — and `--name` (default
  `runner-seed`; a label, not a key, so two runners may share one). It lands registered under `--workspace-id` (default
  `workspace-seed`); `--never-connected` lands it added but never registered — workspace, first registration, last
  contact and roster all `NULL` — and is refused alongside `--workspace-id`, `--subscription` or
  `--declare-empty-roster`, since a runner binds its workspace and declares its roster only when it registers. With
  `--paused` it also lands a pause fact (`runner_pause_facts`) the runner reads back on its pull. Reflection-based.
  `--subscription` (repeatable) declares the roster on the same row, in the exact JSON shape the hub store reads.
  Omitting `--subscription` entirely stores `NULL`, matching an unregistered-roster runner; `--declare-empty-roster`
  stores `[]` instead — a declared roster of zero subscriptions, distinct from `NULL` — and is refused alongside
  `--subscription`, which already declares one. `--sample` (repeatable) lands one `runner_external_usage` row per slug,
  `sampled_at` `AGE_SECONDS` before now, with a synthetic single-window `windows` payload. `--miss` (repeatable) lands
  one `runner_external_usage_misses` row per slug, `missed_at` `AGE_SECONDS` before now, carrying `REASON` verbatim.
  Both share `--subscription`'s `NAME` for a slug they name in common, and default an undeclared slug's `name` to the
  slug itself; both land independently of the roster — a sample or miss for a slug outside `--subscription` is accepted,
  seeding the "reported but not declared" shape a declared roster reads as absent. The runner's served-projects
  declaration is not a flag: on a store whose `runner_registrations` carries `projects`, the row declares the tenant's
  only project by id, `[{"entry": <project_id>, "project_id": <project_id>}]` — the shape the hub's own migration gives
  every runner that declared nothing.
- `create graph --store hub [--name NAME] [--seed N]` — **implemented**. Mints a synthetic workflow graph
  (`domain/hub/graph_seed.py`): a `build` (`executor: runner`) node into a `deliver` (`executor: hub`) node into the
  reserved terminal. `deliver` takes `action: land` (row and `definition_yaml`) when the store's `graph_nodes` carries
  `action`, and the empty-`run:` shape when it does not; either way it routes all four of its choices — `landed` to the
  reserved terminal, and `conflict`, `failure` and `inherited-failure` back to `build`. A freshly provisioned hub mints
  no graph of its own until first ingest, which is exactly why `create chunk` needs one of these. Prints the minted
  graph id.
- `create chunk --store hub --status <status> [--graph NAME] [--node NAME] [--work-ref SRC#REF]... [--runner-id R] [--epoch N] [--chunk-id ID] [--seed N]`
  — **implemented**, the root verb. Composes and writes the exact fact rows
  `blizzard.hub.domain.chunk.model.ChunkFacts.status` reads to arrive at one of the nine derived statuses
  (`domain/hub/chunk_seed.py`, `bzh:facts-not-status` — never a status column). Auto-mints a graph (`create graph`'s own
  logic) when the store holds none — its `deliver` taking `land` when the schema carries `graph_nodes.action`, and
  routing `landed`, `conflict`, `failure` and `inherited-failure` — or reuses one by `--graph NAME`. `--status done`
  travels the graph's own edges — `build --approved--> deliver --landed--> the reserved terminal` — landing two
  transitions under one shared epoch, so the chunk carries two selectable node-steps rather than one; `--node` overrides
  which node the final, terminal-landing hop leaves from (default `deliver`), and naming `build` itself lands that hop
  alone — a self-edge is not one any minted graph carries. Prints the minted chunk id, alone, on stdout — pipeable into
  a sibling verb.
- `create artifact --store hub --chunk ID --name NAME --kind {git_commit,asset} [--repo REPO] [--forge FORGE] [--branch BRANCH] [--commit SHA] [--content TEXT | --content-size N] [--node NAME] [--epoch N] [--seed N]`
  — **implemented**. Lands one `artifacts` row (`domain/hub/artifact_seed.py`) — a peer of `lease_facts`/`usage_facts`,
  not an embedded column on `chunks`. `--kind` constrains the payload flags accepted: `git_commit` requires
  `--repo`/`--branch`/`--commit` (`--forge` optional) and composes the pinned `<branch>:<commit>` ref the chunk page's
  Artifacts tab reads; `asset` requires exactly one of `--content` (landed verbatim) or `--content-size` (a
  deterministic filler body of that many characters, drawn from the seeded RNG so `--seed` reproduces it byte-for-byte).
  Mixing a kind's payload flags with the other kind's is refused loud. `--node` is a graph **node name** — the
  `artifacts` row carries both the node's id and its name, and only the name is the one a reader types (`create chunk`'s
  own convention). Omitted, `--node`/`--epoch` default from the chunk's own newest transition/lease; a transition
  landing on the reserved terminal marker, which is no graph node, falls back to the node it left, so a `done` chunk
  defaults to `deliver` rather than refusing. The composition root does those reads, never the composer
  (`bzh:dependency-injection`). The minted id is a real `art_<ulid>` (the wire's `recorded_at` decodes from it, never
  from `produced_at`), so several calls against one chunk land distinct rows under whatever `(node, epoch)` pairs
  they're given. Prints the minted artifact id, alone, on stdout.
- `create usage --store {hub,runner} --chunk ID --kind {spawn,resume,judge,nudge} --model M --input-tokens N [--output-tokens N] [--cache-read-tokens N] [--cache-create-tokens N] (--cost-usd X | --no-cost) [--estimated-cost-usd X] [--node ID] [--epoch N] [--runner-id R] [--lease-id ID] [--generation N]`
  — **implemented, store-polymorphic**. `--store hub` lands one `usage_facts` row (`domain/hub/usage_seed.py`):
  `--no-cost` lands a genuine SQL `NULL` `cost_usd`, never a fabricated `0.0` — the hub's cost derivation reads a `NULL`
  row carrying no estimate either as a lower bound (`cost_partial`; one paired with `--estimated-cost-usd` reads
  `~$X.XX`, not `+`) — and `--node`/`--epoch`/`--runner-id` default from the chunk's own newest transition/lease when
  omitted. `--estimated-cost-usd` is nullable the same way on either store (omitted lands `NULL`, never `0.0`) — the hub
  reads a non-`NULL` estimate as the `~`-marked share of the chunk's one cost figure, and on `--store runner` it lands
  the runner store's own `usage_facts.estimated_cost_usd`. `--store runner` lands one runner-store `usage_facts` row
  (`domain/runner/usage_seed.py`), keyed by `--lease-id`/`--generation` rather than `--runner-id` — the runner schema's
  own column set — so it requires `--node`/`--epoch`/`--lease-id` explicitly (no defaulting source exists against a
  runner store) and refuses `--runner-id`, naming the column; the hub side likewise refuses `--lease-id`/`--generation`.
- `create lease --store {hub,runner} --chunk ID [--runner-id R] [--epoch N]` — **implemented, store-polymorphic**.
  `--store hub` lands one `lease_facts` row plus, while the epoch is unowned, its `epoch_owners` row
  (`domain/hub/lease_seed.py`) — the same rows `create chunk --status running/delivering` composes internally, so the
  seeded runner owns the epoch and the hub admits its writes there. An epoch another runner or the hub already owns is
  refused, naming the owner; `--runner-id` names the minting runner and is required there. `--store runner` refuses
  `--runner-id` — a runner store's leases are all its own runner's, with no runner column — and lands one `leases` row
  *plus* its `lease_context` sibling, always together (`domain/runner/lease_seed.py`,
  `[--node NAME] [--graph-id ID] [--retries-max N]
  [--seed N]`): the daemon's own lease reads (`list_active_leases`,
  `active_lease_for_chunk`, `latest_lease_for_chunk`, `list_closed_leases`, the escalation select) **inner-join**
  `lease_context`, so a bare `leases` row passes the drift guard but renders nowhere — this verb never composes one
  without the other. `pid`/`process_start_time`/`session_id` land `NULL`, the same as a real mint before spawn-return.
  The runner schema declares no foreign keys: a `--chunk` naming an id no hub store holds is accepted, not refused — a
  daemon wired to a hub that lacks that chunk, or that routes it elsewhere, abandons the lease on its next tick. The hub
  side refuses `--node`/`--graph-id`/`--retries-max`, naming the column, and `--seed` alongside them — the hub path
  mints no id for a seed to pin.
- `create escalation --store hub --chunk ID [--epoch N] [--takeover-command TEXT] [--wrapped-takeover-command TEXT] [--cause {cap,retries}]`
  — **implemented**. Lands one `escalations` row (`domain/hub/escalation_seed.py`); `needs_human` derives from an open
  one. `--cause cap` composes a `takeover_command` carrying recognizable spend-cap wording (mirroring
  `_park_on_cost_cap`'s log-only reason string — never actually written to the real schema, since the real
  `takeover_command` column is cause-agnostic; see the module docstring); `--cause retries` (the default) composes the
  plain generic placeholder. `--takeover-command` overrides either default verbatim. `wrapped_takeover_command`'s
  default (the `blizzard runner takeover` entry point) is a synthesized placeholder regardless of `--cause` — a real
  spend-cap park composes it the same way a retries-exhausted park does. `--wrapped-takeover-command` overrides that
  default verbatim, the same way `--takeover-command` overrides the raw one. Does **not** also write an `event_log` row
  — an open escalation is synthesized into the read-time event feed (`derive_event_feed`), so `create escalation` alone
  is sufficient for it to show up there.
- `create bounce --store hub --chunk ID [--epoch N] [--cause {conflict,checks,master-moved}] [--envelope JSON]` —
  **implemented**. Lands one `chunk_bounces` row (`domain/hub/bounce_seed.py`), served in `ChunkDetail.bounces`.
  `--cause` defaults to `conflict`; `--envelope` must be a JSON object and lands verbatim, defaulting to a minimal one
  naming the cause.
- `create question --store hub --chunk ID --text T [--option TEXT]... [--answer A --answered-by W] [--delivered] [--resumed] [--node NAME] [--runner-id R] [--epoch N] [--seed N]`
  — **implemented**. Lands one open-or-answered `questions` trail (`domain/hub/question_seed.py`); `waiting_on_human`
  derives from an open one. `--answer`/`--answered-by` (required together) also land a `question_answers` row;
  `--delivered` (requires `--answer`) also lands an `answer_deliveries` row. `--resumed` requires `--delivered` and
  lands no fact of its own — the real schema has no dedicated "resumed" row beyond the delivery. Each call mints its own
  question id, so a chunk can carry several independent trails. Prints the minted question id, alone, on stdout.
- `create decision --store hub --chunk ID --choice NAME[=DESCRIPTION]... [--node NAME] [--imposed-by-runner R] [--resolve NAME --resolved-by W] [--epoch N] [--seed N]`
  — **implemented**. Lands one open-or-resolved `decisions` row (`domain/hub/decision_seed.py`); `waiting_on_human`
  derives from a decision no transition has closed, and an open one lists in the fleet's open decisions.
  `--node`/`--epoch` default off the chunk's newest transition and lease, as for `create artifact`.
  `--imposed-by-runner` marks a runner-configured gate; omitted, the gate is graph-declared. `--resolve`/`--resolved-by`
  (required together; `--resolve` must name a `--choice`) also land a `decision_resolutions` row. Prints the minted
  decision id, alone, on stdout.
- `create garden-proposal --store hub --routine NAME --class CLASS [--title T] [--body T] [--created-at ISO8601] [--closure {passed,accepted-minted,accepted-declined}] [--closed-by W] [--seed N]`
  — **implemented**. Lands one open-or-closed `garden_proposals` row (`domain/hub/garden_proposal_seed.py`); no
  already-seeded chunk or routine is required — `--routine` is a plain string column, not a foreign key. `--title`/
  `--body` default to boilerplate derived from `--routine`/`--class`. `--created-at` defaults to now, but an explicit
  ISO-8601 instant is honored verbatim — useful for seeding a proposal outside a verifier's query window. `--closure`
  also lands one `garden_proposal_closures` row: `passed` carries no item outcome, `accepted-minted`/
  `accepted-declined` each carry the matching `item_outcome`; `--closed-by` (requires `--closure`) defaults to
  `"seed-operator"`. Prints the minted proposal id, alone, on stdout.
- `create event --store hub --kind K --severity {info,warning,critical} --message M [--chunk ID] [--runner-id R] [--node NAME] [--detail JSON]`
  — **implemented**. Lands one `event_log` row (`domain/hub/event_seed.py`), the operational event feed. `--runner-id`
  defaults to `--chunk`'s newest lease's runner, or the fixed `rn_` seed runner absent either; an empty `--runner-id ""`
  lands a hub-authored row (`NULL`). `--detail` is opaque JSON, round-tripped only — validated to parse, never
  interpreted. A hub-level kind — an export's (`trace-*`, `egress-*`), `hub-started`, `hub-migrated`, `tenant-closed`,
  `tenant-deleted` — naming no runner, chunk or node lands in the global `hub_event_log` instead, never in a tenant's
  `event_log`, and takes no default runner. An export kind that names one is a runner's report of its own export and
  stays in `event_log`; any other hub-level kind naming one is refused.
- `create runner-pause --store {hub,runner} [--runner-id R] (--local | --fleet) [--reason TEXT]` — **implemented**.
  Lands one pause fact, engaged (`domain/hub/runner_pause_seed.py`): `--local` on the runner's own brake
  (`runner_local_pause_facts`, `--reason` nullable there), `--fleet` on the fleet's brake (`runner_pause_facts`, which
  has **no** `reason` column — `--fleet --reason` fails loud naming the missing column rather than silently dropping
  it). Exactly one of `--local`/`--fleet` is required, and `--runner-id` with `--store hub`. `--store runner` takes
  `--local` only, into the runner's own `local_pause_facts` — the brake its own panel reads, with no runner column, so
  `--runner-id` is refused there.
- `create transcript-segment --store runner --chunk ID --node ID --lease-id ID --session-id ID [--harness-id ID] [--epoch N] [--generation N] [--cursor TOKEN] [--shipped-bytes N] [--shipped-turns N] [--normalizer-version V] [--harness-version V] [--finalized] [--seed N]`
  — **implemented, runner-only**. Lands one `transcript_segments` row (`domain/runner/transcript_segment_seed.py`) — no
  hub counterpart exists. Its required harness provenance defaults to the historical/backfilled `claude_code` owner and
  `--harness-id` selects another owner when the supplied session belongs to one. `--finalized` also stamps
  `finalized_at`; unset, the segment lands open. Prints the minted `seg_<ulid>` segment id, alone, on stdout.
- `scenario board [--chunks N] [--stress] [--seed S] [--url ... | --dir ...]` — **implemented**. One command, one
  ready-to-view board (`domain/hub/scenario_seed.py`), built on the hub-store `create` verbs' own composers for every
  per-concept row; only the `--stress` graph-node extension and the runner roster are composed in that module itself.
  Mints a graph, spreads `N` chunks (default 6) across the nine derived statuses by a fixed, deterministic algorithm
  (see the module docstring), lands a varying cost spread with at least one cost-partial usage fact, an artifact spread
  (the `ready` chunk, an open `waiting_on_human` chunk, and the `done` chunk's own two node-steps each carry one, so a
  chunk detail page's Artifacts tab and its Node history tab's per-step artifact panel both render something on more
  than one chunk), a ceiling-paused runner (`runner_local_pause_facts`, not a `--cause cap` escalation — the module
  docstring explains why), a runner per chunk under a hub-minted `rn_` id and a `runner-NN` name, beside two chunkless
  runners — one registered under the first chunk runner's name, so two runners share a name under distinct ids, and one
  added but never connected — and a mixed-severity event log. `--stress` layers on five deliberately extreme properties
  across three additional rows (see the module docstring): a runner with a long name, a chunk landed on a deliberately
  long custom node name that also carries a deliberately long artifact name, and a second `waiting_on_human` chunk
  carrying two extra independent question trails (multi-question). `--seed` seeds id-minting *and* pins the clock to a
  fixed instant (`create graph`/`chunk`/`question` do the same under `--seed` — `cli.py`'s shared `_seeded_clock`
  helper), so two runs at the same seed compose byte-identical output. A `--seed`ed board's runners all render offline
  (`last_seen_at` pinned to the fixed instant, well outside any liveness window) and every timestamp reads as the fixed
  instant's date — fine for a reproducible demo, but not a "just seeded, live-looking" board. Always the hub store;
  prints the store it wrote to and a per-chunk, per-status summary census, including the artifact count.
- `scenario fleet [--chunks N] [--stress] [--seed S] (--hub-url ... | --hub-dir ...) (--runner-url ... | --runner-dir ...) [--runner-id ID]`
  — **implemented**. `scenario board` seeded into the hub store with every chunk pinned to one runner's hub-minted id —
  and no twin or never-connected runner — then mirrored into that runner's store — the same chunk ids, so the runner's
  own local panel renders leases, asks, escalations, takeovers, environments, and facts alongside the seeded board
  (`domain/runner/scenario_seed.py`); the mirrored `usage_facts` and `transcript_segments` are seeded for store-level
  coherence only — the local API exposes no panel surface for either. Composes exactly two runner-store shapes, both
  dormant: the `waiting_on_human` chunk mirrors as an active lease parked on an open ask (`NULL` `pid`/`session_id`);
  the `needs_human` chunk mirrors as a closed, escalated lease under an open takeover. No `running` chunk is mirrored —
  a runner-held running lease with no worker process is not a state a real fleet can hold, and the running daemon would
  reap it as a stalled attempt within one tick. The runner's own local pause lands engaged, so the mirrored fleet claims
  nothing off the board's `ready` queue. `--hub-url|--hub-dir` and `--runner-url|--runner-dir` are each **required
  explicitly** — neither falls back to `$DATABASE_URL`, since one env var cannot name two stores. `--runner-id` is
  required when only `--runner-url` names the runner store; given `--runner-dir`, the pinned id is read from its host
  file's one `[[runner]] id` (which `blizzard runner
  init` writes once the runner joins its hub) instead — refused for
  a host file with no runner, a runner with no `id`, or several runners — and the two are mutually exclusive, refused
  together. A `--runner-id` the hub store holds no registration for lands one under the `runner-seed` name; a
  `--runner-dir` id it holds none for is refused instead, naming the re-add to run first. A `--chunks` too small for the
  runner half's mirror, or either store target that can't even be opened, is refused before either store is written.
  Writes the runner half's own local-pause brake first — before the hub half's `ready` chunks can land — then the hub
  half, then the rest of the runner half, through independent writes; any write failure names which half, if any, had
  already landed — and because the brake always lands first, every failure past that point names it as landed too,
  distinct from nothing having landed at all. `--seed` reproduces both halves byte-identically, sharing one
  `Clock`/`Random` pair across them. See `blizzard-context:/tooling/store-seeding.md` for the requirement this composes
  around — `--runner-dir` has no `blizzard-host.toml` to resolve `db_url` from, nor a `[[runner]] id` to pin, until the
  runner has joined this hub. A reset of the hub store makes the runner's token unknown there, so the runner re-adds
  itself (`blizzard runner init
  --allow-readd`, under a new id) before this verb can pin it; a runner that has not
  re-joined (`init --allow-readd`) since still holds the id the reset discarded, which this verb refuses — as it refuses
  an id the runner registered with another hub, whose store `--hub-url`/`--hub-dir` should name instead. Never clear the
  mirrored runner's local pause from the panel afterward.
- `starter --env <name>` — **implemented**. Runs `reset --env <name>`, then `fixture apply` of the checkout's
  `fixtures/starter/`. A reset that does not finish ends it with the reset's code; otherwise it exits with the apply's,
  or 3 when only the reset left records unreconciled. The [fixture guide](../../../fixtures/guide.md) owns its use.
- `fixture schema` — **implemented**, prints the fixture JSON Schema without a target. `fixture check` and
  `fixture apply` operate on shell, runners, codebase, backlog, graph, gardening, and activity fixture files. People are adopted by username; conflicting declared fields are reported, and an email held by another username
  is refused. Missing tenant memberships use the declared role. Invitations have unissued tokens. Store batches use
  pending ledger identities to recover safely after a failure; check writes nothing, and an unchanged apply is a store
  and ledger no-op. Backlog fixtures write labels, issues, and threads to the forge in batches, and hub items one
  request each, with pending-row recovery after an interruption. Activity fixtures write a chunk's pull requests to the
  forge in batches, and its landings and bounces to the hub store with the chunk. An activity fixture's `runner: self`
  also writes the env runner's store and session files. See the checkout's [fixture guide](../../../fixtures/guide.md)
  for usage.

## Design

- **No `blizzard` import.** The CLI reflects the target store's schema at runtime (SQLAlchemy `MetaData.reflect`), so a
  hub/runner schema change never forces a mock-repo edit — exactly as the forge mirrors GitHub without importing
  octokit. Each `domain/<store>/*_seed.py` composer independently mirrors the id-prefix/status/kind vocabulary it needs,
  the same precedent `domain/ids.py` set. The one reach into `blizzard` is optional: `reset --store hub` reads the hub
  schema module's `GLOBAL_TABLES` when that module happens to be importable, and otherwise uses its own copy.
- Store access uses the pre-declared `sqlalchemy` + `psycopg` deps against the portable-SQL store surface
  (`bzh:sql-portable`); resolve the target store from `--store` plus the per-verb target flags above. Which store each
  concept is *allowed* is one table, `domain/store_targets.py`, that every verb routes its `--store` through — the
  single home of the refusal a hub-only concept gives `--store runner`, never a per-verb rewording.
- **The drift guard runs before any insert** (`domain/schema_contract.py`): every composed `FactRow` is checked, table
  by table, against the live store's *reflected* schema — the table exists, every supplied column key is a real column,
  and every reflected NOT-NULL/no-default/non-autoincrement-PK column is supplied. A miss is a schema drift — the live
  store moved out from under this tool — and raises `SchemaDriftError` naming the table and the offending column(s),
  never a silently-wrong row. Guide: `blizzard-context:/tooling/store-seeding.md`.
- **The tenant is stamped by the store, never composed** (`domain/seeding.py`'s `stamp_rows`, applied in
  `internal/reflected_store.py` ahead of the drift guard). A table is tenant-owned exactly when its reflected schema has
  a `tenant_id` column; each row written to one gets the resolved tenant, and each `ISeedStore.query` of one reads only
  that tenant's rows — so a `--graph NAME` reuse never crosses into another tenant. The project is stamped the same way:
  a row of a table whose `project_id` is required (not null, no default) gets the tenant's only project, and a
  `runner_registrations` row gets the declaration serving it once that table carries `projects`. A nullable `project_id`
  left out stays `NULL`, the tenant-level row it means, and a value the composer supplies always wins. The project is
  read per write, and only when some row needs it. A `scopes` row likewise gets a minted `scp_<ulid>` `scope_id` once
  the table carries that column. A runner store — one with a `runner_identity` table — gets its runner stamped the same
  way: each row of a table carrying `runner_id`, the identity table aside, takes the id `scenario fleet` pins
  (`--runner-id`, or `--runner-dir`'s `[[runner]] id`) or a `--dir` host file names, else the store's own latest
  identity row. With none of those, a store whose `runner_id` is required refuses the write; an older store leaves them
  `NULL`, for the tightening revision to stamp. Each `outbound_buffer`/`transcript_outbound_buffer` row of a store
  carrying `outbox_counters` takes its `seq` from that runner's lane (`outbound`/`transcript`), advancing the counter in
  the same transaction, so no issued `seq` is reused. Each row of a sequenced fact table (`leases`, `env_bindings`,
  `binding_releases`, `pause_parks`, `pause_park_resumes`, `requeues`) of a store carrying `fact_counters` takes its
  `seq` from that runner's counter, reserved once per write in the same transaction. A hub store's `runner_id` columns
  are never stamped. Because all of these are conditional on the column, the same composers seed a store from before
  tenancy or projects and one after them unchanged.
- **Referential integrity is enforced, not just column shape**: the drift guard above validates a `FactRow`'s shape, not
  whether an id it names (a `--chunk`/`--runner-id` this store never seeded) actually exists.
  `internal/reflected_store.py` turns on sqlite's `PRAGMA foreign_keys=ON` for the engine it writes through (sqlite
  leaves FK enforcement off per-connection by default, unlike postgres) and translates the underlying `IntegrityError` —
  a dangling foreign key, or a unique-constraint clash (e.g. re-running `scenario board` against a store that already
  carries one without an intervening `reset`) — into `SeedIntegrityError`, the same "fail loud" contract as a schema
  drift.
- The concept composers (one `domain/<store>/*_seed.py` module per concept, filed under `domain/hub/` or
  `domain/runner/` by the store its rows land in — the distinction a bare `runner_` prefix cannot carry, since the
  hub-store `runner_pause_seed.py` already spends it on the hub-side fleet concept) are pure functions of already-loaded
  data (`bzh:domain-takes-objects`) returning a `FactRow`/`list[FactRow]` — no SQLAlchemy, no store read of their own.
  `cli.py` (the composition root) does the reads a composer needs — `--graph NAME` reuse, and
  `create usage`/`create event`'s "derive from the chunk's own rows when a flag is omitted" lookups — via
  `ISeedStore.query`, then hands the composed rows to `SeedService.seed`.
- Owns test files `tests/test_mock_data_cli.py` (every implemented verb exercised against a real sqlite store whose
  schema mirrors the hub's own DDL, plus a runner-shaped one for the concepts that live there), and one
  `tests/test_mock_data_<concept>_seed.py` per hub composer module, `tests/test_mock_data_runner_<concept>_seed.py` per
  runner one (each composer's pure per-shape fact set, no store) — including the two scenario composers,
  `domain/hub/scenario_seed.py` and `domain/runner/scenario_seed.py`, which build on the other composers rather than
  against raw tables. The hub-side `runner_pause_seed.py` is the one name the `runner_` test prefix does not track:
  `tests/test_mock_data_runner_pause_seed.py` covers that **hub** composer, while
  `tests/test_mock_data_runner_local_pause_seed.py` covers the runner store's own.
