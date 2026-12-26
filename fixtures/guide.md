# Fixture documents

Fixture documents are YAML data in this checkout, not commands. The library under [`env/`](env/),
[`starter/`](starter/), and [`scale/`](scale/) and the [JSON Schema](schema.json) are checkout-relative assets; they are
not installed as wheel data.

## The starter world

From the mock checkout in a winter workspace, with a provisioned feature environment's hub, mock forge, and runner
running:

```sh
uv run blizzard-mock-data starter --env my-env
```

It runs `reset --env my-env`, then applies [`starter/`](starter/): chunks in every status (one resumed after its answer
was delivered, one whose route holds two environments), a fleet of runners, a forge backlog with issues not yet
ingested, gardening records (four weekly dependency-hygiene sweeps with the findings they left, and proposals in every
closure, two of them answering findings), an event log, and, on the env's own runner, a parked ask, a takeover, and
transcripts, one fanning out to a subagent. What the env's hub, mock forge, and fixture workspace held before is gone,
apart from what a reset keeps: tenants with their `default` project and urgency, people, memberships, and hub-wide
settings. Provisioning an environment never runs it.

It exits `2` before any write when the hub, forge, or runner is down, naming that service. A reset that does not finish
ends it with the reset's code; otherwise the code is the apply's (below), or `3` when only the env shell was left
unreconciled. An apply's `2` leaves the env reset, with nothing of the starter world applied. After exit `4`, run
`starter` again.

A seeded `online` runner reads offline once the hub's `runner_offline_after_seconds` passes, five minutes unless raised.
Delete any tenant of your own first, as [Stress scale](#stress-scale) describes: a second tenant stops the reset at its
runner step.

The apply engages the env runner's local pause and leaves it engaged; see [The env's own runner](#the-envs-own-runner).

## Kinds and their order

Each file declares one `kind`. One apply takes any number of files and writes them in this order, whatever order they
are named in:

| Kind        | Holds                                                                   |
| ----------- | ----------------------------------------------------------------------- |
| `shell`     | Forges, credentials, sources, repositories, projects, urgencies, people |
| `codebase`  | A forge repository's commit history                                     |
| `backlog`   | Forge labels and issues, and hub work items                             |
| `graphs`    | Graph definitions                                                       |
| `gardening` | Scopes, routines, cadences, proposals, routine runs, and findings       |
| `runners`   | Hosts and runners                                                       |
| `activity`  | Chunks and the event log                                                |

Files applied one at a time need what they reference applied first. In the starter library,
[`backlog-billing.yaml`](starter/backlog-billing.yaml) needs [`codebase-billing.yaml`](starter/codebase-billing.yaml),
which creates its forge repository.

## Keys, references, and prefixes

A record with a `key` or `slug` is named by it; a reference is the plain key of a record of the kind the field names.
References resolve against the files of the same apply first, then against what earlier applies left in the env.
[Check and apply](#check-and-apply) says what `--prefix` rewrites.

## Check and apply

From a winter workspace with a provisioned feature environment and its hub and mock forge running, select the
environment explicitly:

```sh
uv run blizzard-mock-data fixture check fixtures/env/shell.yaml --env my-env --report json
uv run blizzard-mock-data fixture apply fixtures/env/shell.yaml --env my-env
```

Run these from the mock checkout in the workspace, or use paths to your own fixture files. Both commands accept one or
more files or directories; directories supply their immediate `*.yaml` files. `--env` is required: targets and `${NAME}`
values come from what `winter` exports for that environment, not ambient database or `BZ_*` variables. The target must
pass the local environment safety checks.

Without `--tenant`, both commands target the env's first tenant. `--tenant <name>` targets a tenant by name. It is found
through the fixture ledger's record of an earlier apply, then by name among the hub's open tenants, and is created when
neither finds it. A name that more than one open tenant holds, with no ledger record, is refused with their ids. `apply`
creates a missing tenant before any other write and records it in the ledger, so a rerun finds the same tenant. `check`
never creates one: it plans against what a new tenant holds and counts the tenant as a prospective create.

New tenants receive packaged graphs, but their inventory is not available before creation. A prospective plan assumes
graph references might resolve and graph definitions might need creating; those results are provisional, not proof of
the packaged inventory. After creating and recording the tenant, `apply` plans again against its actual inventory. A
missing graph reference then fails with exit 4, leaving the tenant and ledger record in place for a rerun. A graph
definition colliding with a packaged graph can instead be reported unreconciled.

`--prefix` rewrites declared keys and their references, and an activity pull request's and `git_commit` artifact's
`branch` and a chunk's `environments`, allowing separate prefixed copies against the env's shared repositories. `--seed`
accepts an integer (default `1`) and affects generated filler, including proposal bodies; it does not determine
invitation tokens. `--report text|json` selects output, defaulting to text. `check` plans without writing, including
without creating a ledger. `apply` creates missing records and adopts existing ones; it does not delete omitted records
or overwrite ordinary differences. Declared differences are reported as unreconciled, while omitted fields are not
compared. On first adoption only, declared changes to the tenant's `default` project and `standard` urgency are allowed;
later applies compare them normally.

Existing active secrets are adopted by name. Secret values are write-only, so an adopted secret's plaintext cannot be
compared with the fixture; a successful report does not establish equality of those values.

Shell `people` declare `key`, `username`, `display_name`, `email`, and `role`. They become hub users and tenant
memberships with the declared role and `operator` as actor; they do not acquire sign-in credentials. A user already held
under the username is adopted and compared, and a missing tenant membership is added. A different declared role is
unreconciled, not overwritten. An email held by a different username is refused before writes, naming both usernames.

Shell `invitations` declare `key`, `email`, `role`, `at`, and optionally `expires` (default `+7d`). They are created for
the tenant with `operator` as creator and a token hash; the token is never issued. Their keys identify them across
retries. Prefixing rewrites person keys, usernames and email local parts, and invitation keys and email local parts.

## Reconciling, the report, and exit codes

A rerun writes nothing that the env already holds. A held record that differs from what the fixture declares is reported
unreconciled, naming the field, and is not written. Reports include created (prospective creates for `check`) and
unchanged counts, field-level unreconciled differences, and elapsed seconds. Prefixed forge repository effects are
counted separately as `forge_repository` from hub `repository` records.

| Exit | Meaning                                                     |
| ---- | ----------------------------------------------------------- |
| `0`  | Done; nothing unreconciled                                  |
| `2`  | Refused before any write: invalid input or an unsafe target |
| `3`  | Done; some records unreconciled                             |
| `4`  | A write failed after writes began; rerunning finishes it    |

A failure can follow confirmed writes; retrying adopts effects already present. Schema validity alone does not imply
that a document can be applied: references are checked against the environment.

## Codebase

Codebase fixtures seed a mock forge repository's commit history. Each declared commit supplies its message, author,
time, and file contents. Authors matching people declared in a shell fixture resolve to their usernames; other authors
are used as written. The forge checks the history before writes: a matching history is unchanged, a different existing
history is reported as unreconciled and not overwritten.

## Backlog

A `backlog` fixture applies `labels`, `issues` and `hub_items`. Labels and issues go to the mock forge, each issue with
its whole comment thread, written or generated. An issue's `repo` is a repository key of this apply or the env's
configuration, and an unknown one is refused. The forge repository behind it must exist too, which a shell record does
not create: a codebase fixture creates it, as does a `--prefix`ed apply of the shell record, and the env's `toy-api` and
`toy-web` come with its fixture workspace. An issue's `author`, and each comment's author and generated-thread author,
is a person key of this apply or an earlier one, and the person's username is the forge author; an unknown one is
refused. A label on an issue must be declared for its repository in this apply or recorded by an earlier apply, or the
apply is refused at the issue's line before any write.

The forge takes items in batches of at most a fixed number of items, labels first. An issue never splits from its
comments, so an issue whose own thread exceeds the cap travels alone in one request. `check` sends each batch once to
read what the forge holds; a first `apply` then sends each batch again with only the absent items, and a rerun that
finds every key sends only the checks. An issue the forge holds with a different title, body, labels, author, state or
comment count is unreconciled, naming the field, and is not written. `--prefix` gives each prefixed apply its own copy
of every issue, under distinct numbers.

Each `hub_items` entry is posted to the hub's work-source route, one request per item, into the declared project. Apply
commits the item's ledger row as pending, with the next ref the hub will issue, before the POST, and marks it done with
the minted chunk afterwards. After an interruption, a rerun adopts the work item with equal title and body in that
project at or after the recorded ref, instead of posting again. When more than one work item qualifies, the apply is
refused with exit status `2`, naming each candidate ref. A held item whose title, body, priority, urgency or project
differs is unreconciled.

## Graphs and gardening

Graph declarations are reconciled by effective graph name through the public graph API, not by ledger identity or a
retired version. A missing non-packaged graph is created; an effective graph is adopted without posting another version.
For a declared definition, parsed YAML data is compared with the held definition: formatting and mapping order do not
matter, but sequence order does. A difference is reported as `definition_yaml`, not written as a new version. Packaged
graph declarations are references only: the named effective graph must already exist; application neither creates nor
renames it.

`check` validates the fixture document's shape, graph names and references, but does not perform the hub's semantic
validation of a new graph definition. The hub validates it when `apply` posts the graph; a definition accepted by
`check` can therefore be rejected during `apply`. The failure exits with status `4` and may follow earlier writes, such
as shell configuration or codebase history. Correct the definition and retry; previously confirmed effects are
reconciled on retry.

Gardening scopes, routines, and cadences are created through public configuration apply after graph creation. Existing
records with declared differences are reported, not edited. References can resolve to records already held or declared
in the same apply, including a routine's graph; missing required references are refused before writes. Garden records
are resolved within their project. For a name-only routine, a prefix applies to its implicit slug, not its display name,
including when that slug is not valid as an explicitly stated slug.

Historical proposals and their optional closures are written to the hub store. Proposal class, title, and body must not
be blank. Proposals carry routine-run lineage and the resolved routine's project. A closure's `by` names a person key,
resolved to the person's hub user ID in `closed_by`, not the key or username. Closures may be passed, accepted with a
minted outcome, or accepted with a declined outcome. A minted closure uses the reserved `hub` source and the proposal ID
as its ref; it does not create a backlog item. A changed declared closure is reported as `closure` and the proposal is
not overwritten. Relative proposal and closure times retain their creation-time anchor on reruns.

Routine `runs` declare `key`, `routine`, `at`, and optionally `scope` (default: the routine's default scope), `mode`
(`full` by default, or `delta`) and `measurement`. Each run is written to the store as its own finished chunk, minted at
`at` with the routine's default urgency, else the tenant's: a closed `hub` work item with ref `run-<key>`, authored by
user `operator`; one hub-owned visit at the routine graph's `garden-deliver` node that leaves by its choice to done one
second after `at`; the `delta` artifact; and the delivered finding set with its measurement and empty revisions. No
runner or agent step, no landing, and no per-repository revision is written. A routine whose graph has no
`garden-deliver` node is refused at the run; a graph not yet readable leaves the plan provisional.

`findings` declare `key`, `class`, `locus`, `summary`, `opened_by` (a run key) and `facts`, each discriminated by
`kind`: `observed {run}` and `gone {run, note}` by a run, which take the run's time; and `resolved`, `gone-confirmed`,
`wont-fix`, `not-a-finding` and `reopened`, each `{by, at, note}`, and `superseded {by, at, note, into}` by a person,
whose `by` resolves to the person's hub user ID. A proposal's optional `findings` lists the findings it answers. An
accepted closure with a minted outcome may set `delivered`, when the minted item landed: every finding the proposal
answers that is still live then becomes `delivered`, with the accepter as actor and the note `delivered by hub:<proposal
ID>`. A later run's `gone` on a delivered finding is written as `resolved`, as the hub does.

A history is judged whole, so runs and findings are named only within one apply: `opened_by`, `run`, `into` and a
proposal's `findings` must resolve to records of the same apply, an exception to the reference rule. Routines, scopes
and people still resolve to held records too. Refused at the file and line, before any write:

- a scope outside the routine's set; two runs of one routine and scope at one instant; a `delta` run with no earlier run
  of the pair; a run or fact dated after the apply
- a fact at or before the fact before it on its finding; a run naming one finding twice; a run of another routine or
  scope than the finding's
- a verb the finding's state disallows: a run or exit verb on an exited finding, `reopened` on a live one
- `superseded` into itself or into a finding not live then
- a blank `class`, `locus`, `summary` or note
- a proposal citing a finding twice, one not opened yet or already exited at the proposal's `at`, or one of another
  routine
- `delivered` at or before its closure's `at`
- a duplicate key, or an unresolved reference

A held run, finding, or declared proposal `findings` list that differs is unreconciled under its field, and a new record
whose history ties to an unreconciled one is not written either. An undeclared `findings` list is not compared.

Prefixing rewrites declared garden identities and links, including run and finding keys and their same-apply links,
person keys, and graph references to declared non-packaged graphs. Packaged graphs stay shared across prefixed copies.
References to held records not declared in the supplied documents remain unprefixed.

## Runners

The `runners` kind writes hosts and runners to the hub store with their presence, brakes, capabilities, gates, version,
declining levers, subscription rosters, bindings, projects, and usage samples and misses as declared. A host or runner
is identified by its ledger key, not its name, so two runners may share a name. An `online` record is last seen at the
apply instant; an `offline` one at `last_seen` (default `-8h`), which must be older than the hub's
`runner_offline_after_seconds`; a `never-connected` one has never registered. Every registered record carries the hash
of a token that is never issued. References to hosts, projects, and people resolve against the same apply first, then
the environment. A runner setting a field of the other placement (hosted or host-less), a subscription outside its
holder's roster, a binding to an undeclared workspace, a too-recent offline `last_seen`, or an unresolved reference is
refused at its line before writes. A held host or runner is compared on every declared field; a difference is
unreconciled under its field path and nothing is written for that record.

For store records, apply commits chosen identities to the ledger as pending before the store batch, commits the batch,
then marks those identities done. After an interruption, a retry reuses the pending identity: it adopts an already
committed record or creates the missing one under that identity. `check` resolves pending identities without writing; an
unchanged apply writes neither store nor ledger. Store rows are written in parameter-limited multi-row batches.

## Activity

The `activity` kind writes chunks to the hub store as the facts the hub derives status from, in every status:
`not_ready`, `ready`, `running`, `delivering`, `paused`, `waiting_on_human` (an open question, or a decision at a
human-judged node or a gate the chunk's runner imposes), `needs_human` (any escalation), `done` and `stopped`. A chunk's
`history` is a list of visits, oldest first, then its current `node`; each visit carries its own lease epoch, owned by
the chunk's runner or, at a hub node, by the hub. Work refs name the backlog's issues, which resolve through the work
source whose locator is the issue's repository. A `done` chunk gets its landing and a closure row per issue. An issue
written by an older build is refused until the backlog is applied again. Only the chunk id is minted; every other id
derives from it, so a retry rebuilds the same rows.

A chunk may declare `minted`, a time in the same grammar as `at`, when it was minted; its promotion, if its status
implies one, falls at that time. A chunk that declares none is minted as its first dated fact allows, else when the
apply runs. A chunk with no history and no dated status fact enters its current node a second after `minted`. A `minted`
later than the chunk's first dated fact is refused at its line.

`questions` are accepted on `running` and `waiting_on_human` chunks, asked at the current visit by its runner. An
answer's `delivered: true` records that the agent resumed with it, a second after the answer; it may sit beside an open
question on a `waiting_on_human` chunk, when the agent resumed and asked again. Every question on a `running` chunk must
be answered, since an open one derives `waiting_on_human`. Declared questions date a chunk on either status.

`environments` are accepted on the claimed statuses, `running`, `delivering`, `paused`, `waiting_on_human` and
`needs_human`: the ids the chunk's live route holds, in order, its `environments_wanted` set to their count. The route
is recorded in the workspace the chunk's runner binds its project to, else under the runner's key. A chunk declaring
none holds a route with no environments and the hub's default of one wanted.

A chunk is refused at its line before any write when the hub would derive another status or the invariants would fail: a
`waiting_on_human` chunk whose questions are all answered; a `running` chunk with an open question or at a hub node; a
runner node or `needs_human` with no runner, except an unclaimed `paused` or `stopped` chunk at the entry node; a node
or choice its graph lacks; history times that do not strictly ascend; an artifact at a node the chunk never visits, or
an asset with no `content`; a runner that does not serve the project; a decision at a node no human judges and its
runner does not gate; a `done` or `stopped` chunk whose issue the forge holds open; an issue with no linked work source
or two live chunks on one issue; a runner the chunk would not record, holding no route and no visit at a runner node;
`work`, `after` or `environments` naming a thing twice; an environment another chunk of the apply holds in the same
workspace; `environments` on a chunk with no runner, run by `self`, or naming a hub item; more `environments` than the
runner's claim limit, which is its bound workspace's `claim_limit` on a host that has connected, else one; and an
`after` cycle or unresolved reference.

A held chunk is compared on every declared field except `repositories` and relative times, with its status derived from
facts; a difference is unreconciled under its field path and nothing is written for it. A claimed chunk's live route is
compared on `environments` in order, an undeclared one as none. A `running` or `waiting_on_human` chunk declaring no
`decision` is compared on its `questions` even when it declares none, an omitted `delivered` as `false`. A chunk naming
a hub item adopts the chunk the hub minted for it and writes its declared state onto it only while the chunk is as the
hub minted it. The hub mints that chunk on the graph the tenant's `default_graph` setting names, so `defaults.graph` does
not apply to it, and a `graph` of its own naming another is refused.

### Delivery

A *land node* is a graph node with `action: land`. Each `pull_requests` entry goes to the mock forge with its chunk, as
a pull request on `branch` against the base branch the hub resolves (the project's `repository_branches` override, else
the repository's `base_branch`), with its declared `commits`, or one commit touching `.blizzard-fixture/<chunk key>`
when it declares none. Title defaults to the branch, and body and author to fixed values, so a rerun compares the same.
The forge keys a pull request by its chunk key and repository, so it never meets an issue's key, and a rerun finds it
there: an apply stopped after the forge write finishes on the next run without a second pull request. A merged pull
request is merged into the base branch by the forge's own merge; an open one is held with its checks pending, so the
land node answers `pending` and polls in place until the node's `poll_timeout` (three hours on `bas-dwf`), then bounces
it as `failure`. In a repository that lands `park`, it answers `awaiting-merge` instead: a wait for a person's merge,
which the poll timeout never charges.

The apply then writes, for every open or merged pull request whatever its chunk's status, a `git_commit` artifact at the
last runner visit before its land visit (unless a declared one names its repository and branch) and its `delivery-pr/`
marker; a merged one also gets its `merged/` marker and landing, with no `repository_id`, each naming the merge commit
the forge put on the base, as a real hub records the landed revision. A merged pull request with no `at` lands when its
chunk left the land visit, else when it entered it; one with an `at` lands in the land visit entered by then, and a
chunk with no history enters its current node no later than its earliest landing. A chunk with a landing that is not
`done` gets a `skipped` closure per forge issue, as a hub with close writes off leaves it, and a pending close intent
per hub item, which the hub drains. A `delivering` chunk keeps its route live.

Each bounce is written with its `bounce-envelope` artifact at the land node, naming the pull requests not landed by
then. A bounce the land node made leaving a declared visit by its choice (`failure` for `poll-timeout`) shares that
visit's lease epoch, and a `bounce-cap` chunk's last bounce shares the escalation's; every other bounce takes an epoch
of its own, held by the hub, in date order. The visit a chunk not `done` stands at must hold the newest epoch, so it is
entered at its latest bounce of an epoch of its own when that is later than declared. A chunk is minted no later than
its first bounce or merged pull request.

Delivery is refused at its line before any write when the hub would not hold it:

- a `delivering` chunk off its land node, or without a pull request in each of its repositories and one open;
- an open pull request whose chunk is `done` or not at its land node, whose `checks` is `passed`, or whose repository
  lands `fast-forward`;
- a merged pull request whose chunk has not visited its land node or that is dated before the chunk first enters it, or
  a merged or closed one with `checks: pending`;
- a closed pull request on a `delivering` or `done` chunk;
- a pull request in a repository not linked to the chunk's project, a second in one repository, or a repository and
  branch another chunk of the apply declares;
- a `git_commit` artifact that names no repository and branch of the chunk's pull requests;
- a bounce cause that is neither a land-node choice nor `poll-timeout`, or a bounce dated after a `needs_human` chunk's
  escalation, after a `done` chunk's end, or later than the facts of the visit the chunk stands at;
- a `bounce-cap` escalation off the land node, or after no more bounces than the node's `bounce_cap` (five when unset).

A pull request the forge holds otherwise is unreconciled naming its field. On a chunk still to be written, neither the
chunk nor any new chunk `after` it is written; on a held chunk, a declared pull request the forge lacks is a difference.
A held chunk's bounces are compared, by cause and absolute time, only when the fixture declares `bounces`. The commit
pointers and hub-node assets the hub's polling or the apply adds are left out of the artifact compare.

### Usage and events

A chunk's `usage` is written as one `usage_facts` row per entry, with the epoch and runner of the visit it sits at. A
written-out row belongs to the chunk's last visit at its `node` and is dated when that visit began; a row with
`cost_usd: null` and no `estimated_cost_usd` reads cost-partial. Generated usage, one row per `every` across `for`, sits
at the last runner node the chunk visited, its `node` whenever that is a runner node, and ends at the apply instant.
Usage never moves a chunk's mint instant.

An event is keyed by its `key`, else `<fixture name>#<n>` by its position, and a generated one
`<fixture name>#generated-<n>`, each taking the apply's prefix; declare a `key` on an event that must keep its row while
events are inserted before it. An event with no message is written with its kind's phrase. One naming a chunk or runner,
and every kind a tenant logs, goes to the tenant's `event_log`; a hub-level kind (a trace or egress export's) naming
nothing goes to the hub's own `hub_event_log`. Generated events name nothing and draw only the kinds the hub records in
a tenant's log: no hub-level kind, since `GET /api/events` reads the tenant's log alone and the hub reads its own log's
newest export rows back as its export state, and no `needs-human`, which the hub only projects from open escalations.
Both logs number their rows themselves, so an event's row carries its minted id as its whole `detail`,
`{"fixture_event":"evt_…"}`, which is how a rerun finds it and how a reader tells fixture events from the hub's own.

Refused at its line before any write: a usage row at a node the chunk never visits or one the hub executes, generated
usage on a chunk with no runner visit, an invalid, zero or negative `every`, or an invalid, negative or out-of-range
`for`; an event key two events share (two fixtures of one name collide by position), an event's unresolved `chunk` or
`runner`, a `chunk` an earlier apply recorded that the store has lost, an invalid or out-of-range `at`, or an invalid,
negative or out-of-range `over`.

A held chunk's usage is compared only when declared, row by row in write order on every field but time: a different row
count is one `usage` difference, a written-out row differs as `usage.<n>.<field>`, and generated usage differs as one
`usage` difference however many rows do. A held event is compared on `kind`, on `chunk`, `runner` and `message` where
declared, and on `at` when absolute; a generated one on `kind` and `message`, so another `--seed` against events the env
already holds is unreconciled. An event naming a chunk the apply leaves unwritten is left unwritten too, unreconciled on
`chunk`; one naming a chunk the env holds names that chunk, whether or not an apply recorded it. A retry adopts an event
its pending ledger row reserved, writes one the store lacks under the same id, and writes again, under a new id, one
whose row is gone.

The env's own runner claims an applied `ready` chunk unless the chunk is `paused`, sits in a tenant that runner does not
serve, or the apply names `self`. Otherwise apply activity into a separate `--tenant` to keep chunks as declared.

### The env's own runner

`runner: self` names the runner in `$BZ_RUNNER_RUNTIME`'s host file; its project bindings and `transcripts_root` come
from its stored settings once it keeps them, as the runner reads them. `transcript` and `takeover` are accepted on its
chunks only. It is refused at the chunk's line, before any write, when the env has no readable host file, runner id or
runner store; when the runner has not registered with the target tenant (a tenant the apply would create included) or
does not serve the chunk's project; when it binds that project no workspace; when a chunk with a `transcript` or
`takeover` has no visit at a runner node; when a `waiting_on_human`, `needs_human` or `paused` chunk sits at a hub node,
having left its runner lease; and, for a `transcript`, when `transcripts_root` is blank or outside
`$BLIZZARD_MOCK_SCRATCH_ROOT/<env>/`. `takeover.by` must resolve to a person.

An event's `runner: self` is written under the runner's id and read back as `self`. It is refused at the event's line
when the env has no readable host file, runner id or runner store, or when the runner has not registered with the target
tenant (a tenant the apply would create included).

An apply that names `self`, on a chunk or an event, and has something to write first engages the runner's local pause,
before any other write, and queues the report that tells the hub. The pause stays engaged. Lifting it lets the runner
act on the mirrored chunks and claim the ready ones; a mirrored chunk's working directory does not exist, so a spawn for
it fails.

After the hub rows, each `self` chunk with a visit at a runner node is mirrored into the runner store as one lease at
its newest such visit, with a session id and an env binding on an environment no workspace declares:

| Status                          | Lease                 | Beside it                         | Env binding |
| ------------------------------- | --------------------- | --------------------------------- | ----------- |
| `waiting_on_human`, questions   | open                  | an ask and park per open question | held        |
| `waiting_on_human`, decision    | closed `parked`       |                                   | held        |
| `needs_human`                   | closed `escalated`    | the declared takeover, open       | held        |
| `running`, `paused`             | open, with no process | an open pause park                | held        |
| `delivering`                    | closed `transitioned` |                                   | held        |
| `done`                          | closed `transitioned` |                                   | released    |
| `stopped`, `ready`, `not_ready` | closed `released`     |                                   | released    |

A `transcript` is one session file under `transcripts_root`, which the runner panel reads, named by a
`transcript_segments` row; a `finalized` one is closed. `generate.subagents`, at most the generated assistant turns,
makes that many assistant turns, from the first, each spawn a subagent through an `Agent` call: a sidecar file under
`<session_id>/subagents/`, linked by the call's result, which the panel nests under that call. A held mirror that
differs is unreconciled under `transcript.finalized`, `transcript` (the session file or a sidecar), `takeover` or
`takeover.at`, and nothing is written for that chunk; a `transcript` or `takeover` declared `null` differs from a held
one. A mirror, session file or sidecar the env has lost is written again while the chunk's hub side matches. The ledger
holds each mirror as a `runner` row naming its lease.

## Stress scale

[`scale/`](scale/) is a 100-chunk world: a project with its own repository, 100 issues, and 100 chunks, each tied to one
of the issues. Its chunks name no runner, so each is `not_ready`, `ready`, `paused`, or `stopped` at its graph's entry
node. [`scale/build.py`](scale/build.py) grows it, from the mock checkout in the workspace, with the env's hub and mock
forge running:

```sh
uv run python fixtures/scale/build.py copies --env my-env --count 1000
uv run python fixtures/scale/build.py single --env my-env --chunks 100000
```

`copies` applies the world `--count` times, copy `n` with `--prefix s<n>-` and `--seed <n>`, so each copy has its own
project, repository, issues, and chunks. `single` generates one world of `--chunks` chunks from the same files and
applies it once under `--prefix one-`. Both build in the tenant `--tenant` names (default `scale`), apart from the env's
first, whose `ready` chunks its runner would claim, and apply the env shell there first, for the forge and credential
the world names. Each apply's seconds and creates are printed as it finishes. A rerun writes nothing, and a run stopped
partway is finished by running it again with the same arguments; a larger count adds to what is there. A failed or
unreconciled apply ends the run with that apply's exit status.

On the reference machine, `amd-9950x-fedora`, with a sqlite hub store that held only the env shell:

| Run                      | Time                                  | Target       |
| ------------------------ | ------------------------------------- | ------------ |
| `single --chunks 100000` | 5 min 36 s                            | under 10 min |
| The same `single`, rerun | 3 min 36 s                            | under 1 min  |
| `copies --count 1000`    | stopped at copy 891, after 55 minutes | under 15 min |

`copies` no longer stops on the hub's urgencies read: it passes copy 597 and reaches copy 890, 89,000 chunks over 890
projects, with the last apply taking 6.8 seconds. It then stops on the mock forge, whose seed request outlasts the
fixture client's five-second timeout as the forge's state grows: the apply exits `4` with `forge request failed`.
Rerunning reapplies every earlier copy, each as a no-op at about 6 seconds, and can stop the same way. Use `single` for
a world of 100,000 chunks.

Applied by hand, the world needs a `--prefix`, which is what creates its forge repository, in a tenant holding the env
shell's forge and credential.

Delete the tenant before `blizzard-mock-data reset --env` or `starter`. A reset keeps tenants, and while the hub holds a
second one the env's runner cannot be added again: the reset fails at its runner step, and the next `service up` leaves
the runner down. With `$BZ_HUB_URL` from `winter workspace env export <env>` (`winter env <env>` on the Python CLI),
read the tenant's id from the listing, then delete it:

```sh
curl -s "$BZ_HUB_URL/api/admin/tenants"
curl -X DELETE "$BZ_HUB_URL/api/admin/tenants/<tenant_id>"
```

A large tenant's delete answers `202` and the hub finishes it in the background; reset once the listing no longer holds
the tenant.

## Write and validate

Choose a kind and give the document `fixture: 1`, `kind`, and `name`. Use the library examples and [schema](schema.json)
for the accepted fields and shapes. Models reject unknown fields, including nested fields. Configure your YAML editor to
associate a fixture with `fixtures/schema.json` for completion and validation, or generate the same schema offline:

```sh
uv run blizzard-mock-data fixture schema > schema.json
```

The command requires no target or services. Schema validation checks document shape, not references against an
environment or whether a world can be applied. The models in `src/blizzard_mock/mock_data/domain/fixture/models/` own
the implemented contract.

## Variables, time, and filler

Strings can contain `${NAME}` placeholders. The parser replaces them only from the explicit mapping its caller supplies;
it does not read the ambient environment. Missing names are refused with a source location. For example, the library
uses `BZ_FORGE_PORT` and `BZ_BASE_BRANCH`: supply both when parsing files that reference them. No other expansion is
performed.

The prefix transform takes a prefix and the complete set of supplied documents. It rewrites declared identities and
references to those declarations, and prefixes the `branch` of each activity pull request and `git_commit` artifact and
each chunk's `environments`; references to undeclared records remain unchanged. It does not rewrite arbitrary text,
forge identities, repository owners, or the reserved `self` reference. The source documents remain reusable.

Time values include `now`, absolute timestamps, and relative offsets such as `-3h`, `-2d4h`, `-2d+40m`, and `+40m`.
`check` and `apply` resolve `now` and offsets against the instant they run. Filler declarations can generate text,
comment threads, usage, events, and transcripts. Generation takes explicit seed, prefix, identity, field, and time
inputs as appropriate: the same inputs produce the same output. Transcript `then` turns follow generated turns. The
schema and fixture models define each filler's accepted shape.

Parsing, ordering, prefixing, time interpretation, and filler expansion are also available as offline building blocks;
those operations alone do not resolve records against an environment or perform writes.
