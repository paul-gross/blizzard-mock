# `blizzard_mock.forge` — mock GitHub forge

## Contract

A standalone HTTP service that mocks the **subset of the GitHub API blizzard
touches**, plus browser destinations for delivery links, covering **two seams
with one vendor surface**:

- **Work-source seam** — issues, with bodies *and comment threads*, served
  **vendor-native** so the hub's GitHub-shaped pass-through reads (D-047 / D-074)
  are exercised against a GitHub-shaped surface.
- **Delivery seam** — PRs, merges, and the states the merge queue must survive
  (D-057 / D-058 / D-065).

**Backing model: a directory of bare git repos** — the *same* `file://` origins
the fixture-workspace (`blizzard_mock.fixture_workspace`) pushes to. This is the
single git truth: issue and PR metadata are mock state, but **mergeability is
computed against real refs**, **merging a PR performs a real merge into the bare
repo's `main`**, and the **external-merge lever is a direct push to `main`** that
a running delivery flow must then detect.

**Stateful and levered.** Explicit controls a test/agent pulls to steer the
forge into a named state instead of contriving it: externally-merged PR, merge
conflict, merge rejected, comment added mid-flight, rate-limited, token
rejected, unreachable.

Nothing off-the-shelf fits (surveyed July 2026, see `implementation/mocking.md`):
octokit mocks intercept at the JS client layer, octokit/fixtures is archived
record-replay, generic mock servers carry no GitHub domain state, and
Gitea/Forgejo are the wrong (GitHub-*like*, not GitHub-native) vendor surface.

## Binary & configuration

Set `BLIZZARD_CLOCK=controlled` and `BLIZZARD_CLOCK_FENCE=1` together to freeze the
clock at startup; otherwise it reads system time.

`blizzard-mock-forge` → `blizzard_mock.forge.cli:main` (a click command). Serves
the FastAPI app via uvicorn. Config is resolved from flags with env fallbacks:

| Setting | Flag | Env | Default |
|---------|------|-----|---------|
| Bare-repo directory | `--repos-dir` | `BZ_FORGE_REPOS_DIR` | *(required)* |
| Bind host | `--host` | `BZ_FORGE_HOST` | `127.0.0.1` |
| Bind port | `--port` | `BZ_FORGE_PORT` | `8080` |
| Listening file | `--listening-file` | — | *(none)* — once serving, `http://<host>:<bound-port>` is written there atomically; with `--port 0` the bound port is the one the OS picked, and every URL the daemon emits carries it |
| Metadata runtime directory | — | `BZ_FORGE_RUNTIME` | *(none)* — use in-memory metadata |

The winter service band injects `BZ_FORGE_PORT` (band +1). `base_url` is derived
`http://{host}:{port}` and used to build vendor-native URLs in responses.

## GitHub REST v3 surface

Vendor-native paths and JSON; a GitHub-shaped client runs unmodified. Token auth
is honored — any token (or none) is accepted unless the `token_rejected` lever is
armed.

| Method + path | Purpose |
|---------------|---------|
| `GET /repos/{owner}/{repo}` | Repo, with `default_branch` read from bare `HEAD` and `allow_merge_commit`, `allow_rebase_merge`, `allow_squash_merge` |
| `GET /repos/{o}/{r}/issues?state=&labels=` | List issues; `labels=` is a comma-separated AND filter, composes with `state=all` |
| `GET /repos/{o}/{r}/issues/{n}` | Get issue (body) |
| `POST /repos/{o}/{r}/issues` | Create issue |
| `GET /repos/{o}/{r}/issues/{n}/comments` | List the comment thread |
| `POST /graphql` | The batch read of issues and pulls: `repository(owner:, name:)` holding aliased `issueOrPullRequest(number:)` fields selecting `title`, `body` and, when asked, `comments { nodes { body } }`; a missing number answers a null alias with a `NOT_FOUND` error |
| `POST /repos/{o}/{r}/issues/{n}/comments` | Add a comment (issue or PR) |
| `GET /repos/{o}/{r}/labels` | List repo-level label definitions |
| `POST /repos/{o}/{r}/labels` | Create a repo-level label; 422 if the name already exists |
| `GET /repos/{o}/{r}/issues/{n}/labels` | List an issue's labels |
| `POST /repos/{o}/{r}/issues/{n}/labels` | Add label(s) to an issue (idempotent) |
| `DELETE /repos/{o}/{r}/issues/{n}/labels/{name}` | Remove one label from an issue; 404 if not set |
| `GET /repos/{o}/{r}/pulls?state=&base=&head=&sort=&direction=&page=&per_page=` | List PRs. `head` is `<owner>:<branch>`; `sort` is `created` (default) or `updated`; `direction` defaults to `desc` for `created`/no sort, `asc` otherwise, ties by number; `per_page` caps at 100 and a paged answer carries a `Link` header (`next`/`last`, `prev`/`first`) |
| `POST /repos/{o}/{r}/pulls` | Create PR (`head`/`base` branches); 422 if an open PR already exists for the same `head`/`base` |
| `GET /repos/{o}/{r}/pulls/{n}` | Get PR — live `mergeable`/`mergeable_state`, `rebaseable` (false while the PR is dirty or its head carries a merge commit past its base, whatever the settings), `merged` |
| `PATCH /repos/{o}/{r}/pulls/{n}` | Close a PR without merge (D-065 terminal) |
| `PUT /repos/{o}/{r}/pulls/{n}/merge` | Real merge into `base` by `merge_method` — a merge commit, one squash commit on the base tip, or a forced rebase; 405 conflict, 405 `This branch can't be rebased` for a rebase of a head carrying a merge commit, 409 stale-sha |
| `PUT /repos/{o}/{r}/pulls/{n}/update-branch` | Merge `base` into head (advances `head.sha`), clears `stale_branch` → 202; 409 stale `expected_head_sha` |
| `GET /repos/{o}/{r}/pulls/{n}/merge` | Merged-check → 204 / 404 |
| `GET /repos/{o}/{r}/commits/{ref}` | Resolve a commit |
| `POST /repos/{o}/{r}/check-runs/{id}/rerequest` | Acknowledge a check-run re-request with `201 {}` — runs are derived live, so nothing is reset |
| `POST /repos/{o}/{r}/actions/jobs/{id}/rerun` | Acknowledge an Actions job re-run with `201 {}` — a check run's id is its job id; nothing is reset |
| `GET /repos/{o}/{r}/commits/{ref}/statuses?page=&per_page=` | Commit status history, newest first, empty by default; paginated with a `Link` header |
| `GET /repos/{o}/{r}/commits/{ref}/status?page=&per_page=` | Combined status: latest entry per context, `pending` for an empty history; paged with a `Link` header and a total over all contexts |
| `GET /repos/{o}/{r}/commits/{ref}/check-runs?page=&per_page=` | List check runs against `ref` — `{"total_count": N, "check_runs": [...]}`; paged with a `Link` header and a total over all runs. The runs `ref_checks` armed against its revision, else derived live from the lever set |
| `GET /repos/{o}/{r}/compare/{base}...{head}` | Compare two refs (slashed branch names allowed) — `status` (`identical`/`ahead`/`behind`/`diverged`), `ahead_by`, `behind_by`, `merge_base_commit`, `commits` (`base..head`, oldest first, with `parents`), `files` (merge base → head diff: `filename`, `status`, `sha`, `additions`, `deletions`, `patch`, `previous_filename` on rename); 404 if either side does not resolve |
| `GET /repos/{o}/{r}/git/commits/{sha}` | Immutable commit, tree SHA, parents, author and message |
| `GET /repos/{o}/{r}/git/trees/{sha}?recursive=1` | Tree entries, including modes, object types, SHA and sizes; `truncated: false` |
| `GET /repos/{o}/{r}/git/blobs/{sha}` | Immutable blob with base64 content |
| `GET /repos/{o}/{r}/rules/branches/{branch}` | The ruleset rules on a branch, armed by `branch_rules`: one entry each for `required_linear_history`, `required_signatures`, `pull_request` (`parameters.required_approving_review_count`), `required_status_checks` (`parameters.required_status_checks: [{context}]`), each with `ruleset_source_type`, `ruleset_source`, `ruleset_id`; `[]` when unarmed or armed as classic protection |
| `GET /repos/{o}/{r}/branches/{branch}` | A branch: `name`, `commit.sha`, `protected`, `protection.required_status_checks` (`enforcement_level`, `contexts`, `checks: [{context, app_id}]`) — classic protection's required checks when `branch_rules` is armed as `classic`, else unprotected and empty; 404 `Branch not found` |
| `GET /repos/{o}/{r}/git/ref/{ref}` | Resolve a ref (e.g. `heads/main`) → sha |
| `POST /repos/{o}/{r}/git/refs` | Create a branch (`{"ref": "refs/heads/x", "sha"}`) → 201; 422 `Reference already exists` |
| `PATCH /repos/{o}/{r}/git/refs/{ref}` | Fast-forward a ref (`force` skips the check); 422 when not a fast-forward |
| `DELETE /repos/{o}/{r}/git/refs/heads/{b}` | Delete a branch → 204; 422 `Reference does not exist`. Open pulls headed or based on it close |
| `POST /repos/{o}/{r}/merges` | Merge branch `head` into `base` outside any PR → 201 with the merge commit (first parent is the base), 204 when the base already holds the head, 409 on conflict, 404 when a side is missing |
| `GET /app/installations/{id}` | App JWT (`Bearer`, RS256 over the App's registered key). `200 {id, app_id, permissions, suspended_at}`; `401` bad JWT; `404` unknown installation or another App's |
| `POST /app/installations/{id}/access_tokens` | App JWT; body `{permissions?}`. `201 {token, expires_at, permissions}` — a `ghs_` token; `401` bad JWT; `404` unknown; `403` suspended; `422` a requested permission not granted |
| `GET /healthz` | Liveness |

## Conditional reads and rate headers

Over the `/repos/` surface only (`/_levers`, `/_seed`, `/healthz`, the docs routes, and the
browser pages carry neither):

- Every `200` `GET` answers a strong `ETag`, a hash of its body, so it changes
  exactly when the answer does. A matching `If-None-Match` answers `304` with that
  `ETag` and the rate headers — and spends nothing.
- Every other answer that reaches a route spends one request from its credential's
  window and carries `X-RateLimit-Limit`, `-Remaining`, `-Reset` (epoch seconds), and
  `-Resource: core`. The credential is the one in `Authorization` (`token X` or
  `Bearer X`); a request with none shares one anonymous bucket. A window opens at a
  bucket's first counted answer and restores to the limit at its reset, an hour on.
- `POST /graphql` draws from its own window per credential and answers
  `X-RateLimit-Resource: graphql`. A window at zero answers `200` with a `RATE_LIMITED`
  error and the window's `X-RateLimit-Reset`, spending nothing, as GitHub's GraphQL does.
  `rate_budget` with no `token` reaches this window too; a named token reaches only its
  `core` window.
- Every answer, the exempt routes and lever refusals included, carries a unique
  `X-GitHub-Request-Id`.
- Counting down never refuses. Only `rate_limited` and `secondary_rate_limited` do,
  and a lever refusal is answered before anything is counted.

## Strict tokens and App installations

Every addition here is off by default: with `strict_tokens` unarmed, any `Authorization`
header (or none) reaches every route, and `/repos/…` routes enforce nothing.

Arming `strict_tokens` makes `/repos/…` and `/graphql` authenticate (`/_*`, `/healthz`, the docs,
the browser pages, and `/app/…` stay outside it). A credential is a registered PAT
(`register_token`) or a minted installation token; an unregistered, absent, revoked, or expired
one — or one minted under a suspended or deleted installation — answers `401 Bad credentials`,
before anything is counted. Three kinds of credential:

- **classic** — reaches every route; `X-OAuth-Scopes` echoes its `scopes`.
- **fine-grained** — reaches every route except the permissions GitHub withholds from
  fine-grained tokens on a private repository (`FINE_GRAINED_WITHHELD`, today `checks: read`,
  held in `domain/apps.py`): `403 Resource not accessible by personal access token`. A
  repository is private while `private_repository` holds for it (its JSON then says
  `"private": true`).
- **installation** — the permissions it was minted with, capped by the installation's current
  grant (so `set_permissions` refuses tokens already minted), plus `metadata: read`. A route it
  does not cover answers `403 Resource not accessible by integration` with
  `X-Accepted-GitHub-Permissions: <name>=<level>`; a repository the installation no longer lists
  answers `404`.

Each `/repos/…` route declares its permission (`write` covers `read`):

| Permission | Routes |
|------------|--------|
| `metadata: read` | `GET /repos/{o}/{r}`, `GET …/rules/branches/{branch}` |
| `issues: read` / `write` | `GET` / `POST`, `PATCH` on issues, comments, repo labels, an issue's labels |
| `pull_requests: read` / `write` | `GET` pulls, a pull, `GET …/merge` / `POST`, `PATCH` pulls, `PUT …/update-branch` |
| `contents: read` / `write` | `GET` commits, compare, `git/ref`, `branches/{branch}` / `PUT …/merge`, `git/refs` writes, `POST merges` |
| `checks: read` / `write` | `GET …/check-runs` / `POST …/rerequest` |
| `actions: write` | `POST …/actions/jobs/{id}/rerun` |

`/graphql` authenticates but does not authorize. A minted token lives `token_lifetime` seconds
(default 3600) on the forge's clock.

| Lever | Shape | Effect |
|-------|-------|--------|
| `strict_tokens` | state (global) | Authentication and per-route permissions, as above |
| `private_repository` | state (per repo) | The repository answers `private: true`; fine-grained withholdings apply |
| `register_token` | action (`token`, `token_kind` `classic`/`fine-grained`, `scopes`) | Registers a PAT |
| `register_app` | action (`app_id`, `public_key` PEM) | Registers an App |
| `register_installation` | action (`installation_id`, `app_id`, `repositories`, `permissions`) | Registers an installation, replacing one of the same id — the way to restore a suspended one |
| `token_lifetime` | action (`seconds`) | Lifetime of tokens minted from then on |
| `revoke_token` | action (`token`) | The token answers `401` from then on |
| `suspend_installation` | action (`installation_id`) | Mint → `403`, `GET` shows `suspended_at`, its tokens → `401` |
| `delete_installation` | action (`installation_id`) | Mint and `GET` → `404`, its tokens → `401` |
| `remove_repository` | action (`installation_id`, `repo`) | The installation's tokens → `404` on that repository |
| `set_permissions` | action (`installation_id`, `permissions`) | Replaces the installation's grant |

The App JWT's `exp`, `iat`, and the minted token's expiry are judged on the injected clock; `exp`
must be in the future and at most ten minutes ahead, `iat` no more than a minute ahead.
`POST /_levers/reset` clears the registry and restores the default lifetime.

## Browser destinations

The `html_url` on a PR and commit resolves to a small browser-readable page on
this same forge: `GET /{owner}/{repo}/pull/{number}` and
`GET /{owner}/{repo}/commit/{sha}`. Both look up the actual PR or bare-repo
commit; an unknown reference returns 404. The page displays the repository,
PR disposition or commit message, and the landed SHA when a PR has merged.

## Test control: repositories on demand (`/_repos`)

`POST /_repos` with `{"owner", "name", "seed"}` (`seed` defaults to `toy-api`, any `TOY_REPOS` name)
creates the bare repo `<repos-dir>/<owner>/<name>.git` with one seed commit on `main`, and serves it
from the next request with empty issues, pulls, and labels. Answers `201 {full_name, origin,
default_branch}`, `409` when it exists, `422` for an invalid owner or name or an unknown seed. Test
control, not GitHub surface; exempt from the request-scoped levers like `/_levers`.

## Fixture seed control (`/_seed`)

The seed routes are test controls, not GitHub endpoints. Discover their request and
response shapes in the forge's OpenAPI document at `/openapi.json` or interactive
docs at `/docs`. For field semantics and validation, see `api/seed.py`, the seed
models in `domain/seed.py`, and the history and transaction ports in
`domain/git.py` and `domain/transactions.py`.

- `POST /_seed/repos` creates a bare repository with the supplied default branch
  and commit history. An existing matching history answers `200`, a new repository
  `201`, and a differing one `409`; it does not overwrite existing history. Merge
  commits on the default branch's first-parent line after the declared history, as
  a merged pull request leaves, do not make it differ; a differing, missing or extra
  non-merge commit does.
  Set `check: true` to get the decision without creating the repository.
- `POST /_seed/batch` seeds labels, issues, comments, and pulls against existing
  repositories. Supply comments alongside their issue in the same batch; issue and
  pull keys identify previously seeded objects per repository. Repeated seeds
  report existing objects and any differences rather than overwriting them.
  A pull's differing live commits report UTF-8 file contents as strings, deletions
  as `null`, and non-UTF-8 contents as `{"encoding": "base64", "content": "..."}`.
  Results identify created or existing objects; `check: true` previews the batch
  without committing it. Pull seeds can write branch history and merge into the base;
  a pull's result carries its branch's `head_sha` and, once merged, the
  `merge_commit_sha` its merge put on the base, on a rerun or check too.
- `POST /_seed/reset` clears the forge's metadata and seed bindings,
  levers, check and status data, and App registry, and invalidates the forge's
  opened-repository cache. It preserves the request journal, rate plumbing, and
  clock. It does not write to git or remove repositories or refs; client caches
  are unaffected.

Without `BZ_FORGE_RUNTIME`, seeded metadata and key bindings live only for the forge
process. With it set, metadata lives in `forge.db` within that directory and
survives restart; bare git repositories are separate in either mode. Resetting
metadata does not undo git history created by seeding, so a later seed must
account for the refs left behind.

Metadata writes commit before success is returned; shutdown closes the backing
store rather than saving a final snapshot. An unreadable, corrupt, or unsupported
database stops startup rather than silently discarding the existing world.

## Lever surface (`/_levers`)

With the controlled clock enabled, `GET /_clock` reads `now` and `POST /_clock`
accepts either `{"to": "<offset datetime>"}` or `{"advance_seconds": 1.5}`.
Moves cannot go backwards. Resets do not move the clock; these control routes are
hidden from OpenAPI and bypass request levers.

`GET /_levers` (catalog + active), `POST /_levers/{kind}` (arm / fire),
`DELETE /_levers/{kind}?repo=&number=&branch=&pattern=` (clear), `POST /_levers/reset`
(which also clears the armed check runs, status histories and read errors, the rate windows, and the App registry). The
`/_levers` surface is exempt from the request-scoped levers so a test can always
clear one it armed.

| Lever | Shape | Effect |
|-------|-------|--------|
| `externally_merged` | action (repo, number, `method`) | Real merge of head→base outside the PR flow by `method` (`merge` by default, `squash`, or `rebase`); marks PR `merged_by: external` — the direct push a polling delivery flow must detect (D-065) |
| `comment_midflight` | action (repo, number, body) | Appends a comment to a live thread (D-074) |
| `merge_conflict` | state (per PR) | `mergeable=false`/`dirty`; merge → 405 |
| `merge_rejected` | state (per PR) | Merge → 405 with an optional `message` (branch policy) |
| `stale_branch` | state (per PR) | `mergeable_state=behind` — base moved, no conflict; `PUT .../update-branch` clears it and advances the head → `clean` (the self-heal path) |
| `checks_pending` | state (per PR) | `mergeable_state=blocked` — content-mergeable but required checks/reviews not green yet; cleared to stand in for "CI went green" |
| `checks_failed` | state (per PR) | One `completed`/`failure` check run on the PR head; also forces `mergeable_state=blocked` — an armed PR is never green with a red check |
| `base_checks_failed` | state (per repo) | One `completed`/`failure` check run read against the revision the default branch resolves to — "the base gate was already red", independent of any PR |
| `ref_checks` | action (repo, ref, checks) | Arms named runs (`{name, status}`, status `pending`, `failed`, or `success`) against the revision `ref` resolves to. A run of an existing name replaces it, a new name adds a run beside the others, an empty list arms "no runs". Armed runs are answered as they are; any other revision keeps the derived run |
| `ref_statuses` | action (repo, ref, statuses) | Replaces the status history of the revision `ref` resolves to. Supply newest-first entries `{context, state, description?, target_url?}`; states are `error`, `failure`, `pending`, `success`. An empty list clears the history. |
| `status_read_error` | action (repo, ref, status_code) | Status reads for the resolved revision return 401, 403, 500, or 503; null clears the error. Other revisions and check-run reads are unaffected. |
| `branch_protected` | state (repo, branch) | `PATCH git/refs` on the branch → 422 `Protected branch update failed…`. Scoped by branch, so several coexist; clear with `?branch=` |
| `ruleset` | state (repo, pattern) | `POST git/refs` and `POST /merges` (by base) on a branch matching the glob → 422 `Repository rule violations found…`. Scoped by pattern; clear with `?pattern=` |
| `branch_rules` | state (repo, branch, `rules`) | `rules` is `{source?, linear_history?, required_signatures?, required_approving_review_count?, required_checks?}`; `source` is `ruleset` (default) or `classic`. Served on the two branch reads above, and enforced by `PUT .../merge` into the branch as 405, one paragraph per broken rule — under `Repository rule violations found` for a ruleset, bare for classic: `This branch must not contain merge commits.` (the `merge` method only; `squash` and `rebase` never by itself), `Commits must have verified signatures.` and `At least N approving review(s) is/are required by reviewers with write access.` (always: the mock neither signs nor reviews), `Required status check "x" is expected.` / `is in progress.` / `is failing.` by the head's check run or latest status of that name. Scoped by repo and branch; clear with `?repo=&branch=` |
| `rebase_merge_disallowed`, `squash_merge_disallowed` | state (per repo) | Disable the respective method in repository settings and merge enforcement |
| `merge_method_refused` | state (repo, optional number, `method`, optional `message`) | Refuse only that otherwise enabled method; clear all methods for the scope with DELETE |
| `merge_commits_disallowed` | state (per repo) | Repository settings report `allow_merge_commit: false`; `PUT .../merge` with the `merge` method → 405 `Merge commits are not allowed on this repository`; `squash` and `rebase` are admitted |
| `rate_budget` | action (token?, remaining?, reset?) | Sets a token's rate window — `reset` in epoch seconds, as the header; with no `token`, every bucket, present and future |
| `rate_limited` | state (global/repo) | 403 + `X-RateLimit-*` headers, `Remaining: 0` and the bucket's window `Reset`; optional `remaining` self-expiry |
| `secondary_rate_limited` | state (global/repo) | 403 whose message names a secondary rate limit, with `Retry-After` and the bucket's live `Remaining` untouched; optional `remaining` self-expiry |
| `token_rejected` | state (global/repo) | 401 `Bad credentials` |
| `unreachable` | state (global/repo) | 503 |
| `sso_required` | state (global/repo) | `/repos/…` requests → 403 `Resource protected by organization SAML enforcement…` with `X-GitHub-SSO: required; url=…` |
| `latency` | state (global/repo, `seconds`) | Each matching request waits `seconds` before it is answered; `seconds` is required |

## Request journal (`/_journal`)

Every request outside the exempt routes (`/_levers`, `/_journal`, `/_repos`, `/_seed`, `/_clock`, `/healthz`, the docs routes)
is journaled in arrival order as `{method, path, status}` — the status it was answered, a lever refusal included. A
request takes its place when it arrives, so a `latency`-delayed request keeps its position; a read lists only answered
requests. The journal holds the latest 10,000 entries (`JOURNAL_CAPACITY`); past that, the oldest is dropped.
`GET /_journal` answers `{"entries": [...]}`; `DELETE /_journal` clears it. Both
`POST /_levers/reset` and `POST /_seed/reset` leave it alone.

## Recorded decisions (corpus was silent)

- **Metadata lifetime is optional; git remains separate on-disk truth.** By default,
  issue/PR/comment metadata and merge dispositions live in memory. Setting
  `BZ_FORGE_RUNTIME` persists forge metadata in SQLite across restarts; the request
  journal and rate-limit ledger remain in memory. SQLite commits are atomic, but
  SQLite and git publication are not jointly crash-atomic.
- **Repo resolution is permissive** (the fixture-workspace scaffold owns the
  on-disk names): `{owner}/{repo}` resolves to the first valid git repo among
  `<dir>/owner/name(.git)`, `<dir>/name(.git)`, `<dir>/owner__name(.git)`.
- **Issue and PR numbers share one per-repo counter**, mirroring GitHub.
- **A listing that names no `per_page` is unpaged.** Every match is page 1 and later
  pages are empty, rather than GitHub's thirty, so a client that never names it (a
  supported release's `land_common.py`) still sees every pull. With no `sort`, a
  listing is newest first, as GitHub's is.
- **A closed pull freezes its head.** Closing, merging, or deleting the head branch pins
  the pull's `head.sha`, so a pull whose branch is gone still lists; deleting a branch
  closes the open pulls it heads or is based on.
- **Rebase and squash landings.** The mock forces a rebase replay even when the head already descends from the base.
  Unlike GitHub's rebase-and-merge, which always creates new commit SHAs, Git can reproduce the same SHA in the mock
  when a replayed commit's content and metadata are identical. A squash is one commit whose only parent is the base tip.
- **GraphQL branch updates** accept `updatePullRequestBranch` with `input` variables `pullRequestId`, `expectedHeadOid`, and `updateMethod` (`REBASE` or `MERGE`). Pull node IDs appear as REST `node_id` or in `repository { pullRequest(number:) { id } }`. Rebase updates the head ref only, guarded by the expected head; REST update continues to merge.
- **`/graphql` parses a restricted shape** rather than running a GraphQL engine: it reads the
  `owner` and `name` variables and the aliased `issueOrPullRequest(number:)` fields by pattern, and
  returns `comments` only when the query text selects them. Any other query answers an `errors` entry,
  so a client drifting from the shape fails loudly instead of being guessed at.
- **The default rate limit is 5000**, GitHub's own, held in `DEFAULT_RATE_LIMIT`. Hub
  traffic carries one token, so the counted `/repos/` requests in a suite's forge logs
  bound what that token spends in an hour; measured when the forge grew them, the full
  crash sweep totalled 446 across its seven workers' forges, and the journey 47 up to
  its takeover step — both far under 5000, so the limit stays GitHub's.
- **Merges run in a throwaway linked worktree** with the forge's own committer
  identity, so the bare repo needs no configured identity.

## Architecture

- `domain/` — dependency-free core (`bzh:domain-core`): models, errors, levers,
  the git/state/lever/check-run/rate-ledger/clock Protocol seams, and `ForgeService`
  (the rules, including every refusal).
- `internal/` — package-private adapters (`bzh:dependency-inversion`): the
  GitPython git backend, in-memory and SQLite metadata stores, in-memory rate ledger,
  and git-error factory.
- `domain/apps.py`, `domain/app_service.py` — the credential and App model (`MockApp`,
  `MockInstallation`, `MockToken`, the `IAppRegistry` seam) and `AppService`, the rules for
  authentication, JWT checks, mint, and per-route authorization; the composition root
  selects the in-memory or SQLite registry.
- `domain/seed.py`, `domain/seed_service.py` and the seed, git, and transaction
  ports — seed models, reconciliation and transaction rules; `api/seed.py` exposes
  the controls, backed by the selected metadata stores and git adapter.
- `api/` — GitHub-shaped and seed routers (controllers delegate writes to domain services,
  `bzh:controller-read-only`) + serialization + the request-lever middleware and the conditional/rate middleware
  inside it.
- `app.py` — the composition root wiring it all (`bzh:dependency-injection`).

Owns `tests/test_forge_smoke.py`, `tests/test_forge_refs.py`,
`tests/test_forge_listing.py`, `tests/test_forge_levers_policies.py`, `tests/test_forge_apps.py`,
`tests/test_forge_rate.py`, `tests/test_forge_seed.py`, `tests/test_forge_seed_keys.py`,
`tests/test_forge_seed_reconcile.py`, `tests/test_forge_seed_validation.py`, `tests/test_forge_seed_optional.py`,
`tests/test_forge_seed_reset.py`, `tests/test_forge_transactions.py`, and
`tests/test_forge_request_isolation.py` —
unit + component coverage (`blizzard-mock:unit-test`),
real bare repos in tmp dirs.
