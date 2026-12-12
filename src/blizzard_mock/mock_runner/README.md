# `blizzard_mock.mock_runner` — mock runner

## Contract

A standalone, **stateful** service that stands in for a runner so the **hub** can be built and service-tested against it
(`implementation/mocking.md`, "the hub → run it against the mock runner"). The real runner is **outbound-only** — it
calls the hub, the hub never calls it — so the mock runner is not a passive server but a **controllable driver**: it
performs the runner's outbound protocol (register → peek → claim → complete) against a real (or mock) hub, and its
**levers** distort those outbound calls so the hub-under-test meets each named misbehaviour over the wire.

It mirrors the real runner's outbound surface **without importing `blizzard`**.

## Binary & configuration

Set `BLIZZARD_CLOCK=controlled` and `BLIZZARD_CLOCK_FENCE=1` together to freeze the clock at startup; otherwise it reads
system time.

`blizzard-mock-runner` → `blizzard_mock.mock_runner.cli:main` (a click command).

| Setting                 | Flag               | Env                      | Default                                                                                                                                                                               |
| ----------------------- | ------------------ | ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Control-API host        | `--host`           | `BZ_MOCK_RUNNER_HOST`    | `127.0.0.1`                                                                                                                                                                           |
| Control-API port        | `--port`           | `BZ_MOCK_RUNNER_PORT`    | `8431`                                                                                                                                                                                |
| Listening file          | `--listening-file` | —                        | *(none)* — once serving, `http://<host>:<bound-port>` is written there atomically; with `--port 0` the bound port is the one the OS picked, and every URL the daemon emits carries it |
| Hub to drive            | `--hub-url`        | `BZ_HUB_URL`             | `http://127.0.0.1:8421`                                                                                                                                                               |
| Bearer token            | `--token`          | `BZ_HUB_TOKEN`           | none — added at the hub on start                                                                                                                                                      |
| Runner name             | `--name`           | `BZ_MOCK_RUNNER_NAME`    | `runner-mock`                                                                                                                                                                         |
| Reported runner version | —                  | `BZ_MOCK_RUNNER_VERSION` | `0.5.0` — set to the candidate runner version when driving a version-gated hub                                                                                                        |

The token is the driver's only identity: every hub call presents it as `Authorization: Bearer`, and no request body
names the runner. Started without one, the driver adds itself at the hub (`POST {hub}/api/runners` under its name)
before serving, as `blizzard runner init` adds a runner that holds no token, and presents the minted token from then on.
Its hub-minted id is learned from its first registration's reply.

## Surface

With the controlled clock enabled, `GET /_clock` reads `now` and `POST /_clock` accepts either
`{"to": "<offset datetime>"}` or `{"advance_seconds": 1.5}`. Moves cannot go backwards. Resets do not move the clock;
these control routes are hidden from OpenAPI.

- **Runner-mirror** (its own served surface): `GET /api/health`, `GET /api/ready`.
- **Drive plane** — a test POSTs these and the driver performs the runner-role call against the hub, returning what it
  observed over the wire:

  | Route                                                                                                    | Effect                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
  | -------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
  | `POST /_drive/register`                                                                                  | `POST {hub}/api/fleet/runners` — join the fleet                                                                                                                                                                                                                                                                                                                                                                                                                                    |
  | `POST /_drive/peek`                                                                                      | `GET {hub}/api/fleet/queue/peek`                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
  | `POST /_drive/peek-matched` `{capabilities?, policy?, enrolled?}`                                        | `POST {hub}/api/fleet/queue/peek` under this driver's own identity, capabilities and policy asserted directly, opted in to `repository_targets`; a later claim of a peeked chunk echoes the targets the peek named (an empty `capabilities` matches nothing, as on the real hub); a refusal is reported as is — like the real runner, the driver sends no other peek after it. `enrolled=false` presents no identity, driving the tokenless case the mock hub always refuses `401` |
  | `POST /_drive/claim` `{chunk_id}`                                                                        | `POST {hub}/api/fleet/routes`; on success records the held lease and pushes a `lease.minted` fact via `POST {hub}/api/fleet/events` (advances the hub's fence, D-044), stamped with the claim's own route token                                                                                                                                                                                                                                                                    |
  | `POST /_drive/claim-next` `{environment_ids?, strict?}`                                                  | Peeks, selects, and claims in one call — the mock's structural sibling of the real runner's own selection seam. `strict` (default `false`) reaches past a `blocked` head for the first unmarked entry; `true` holds at a `blocked` head and claims nothing                                                                                                                                                                                                                         |
  | `POST /_drive/complete` `{chunk_id, choice, reason?, artifacts?}`                                        | Submits the held node-step's epoch-fenced completion; advances the held lease on `next`. `reason` carries the optional explanation for the selected edge. `artifacts` (optional, default `[]`) are the submission's `produces:` artifacts (`SubmittedArtifact` dicts — `{name, kind, content, attached}`), letting a service test drive the hub's `produces_mode=enforce` backstop over the wire                                                                                   |
  | `POST /_drive/get-chunk` `{chunk_id}`                                                                    | `GET {hub}/api/fleet/chunks/{id}`                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
  | `POST /_drive/escalate` `{chunk_id, takeover_command?, wrapped_takeover_command?}`                       | Pushes an `escalation.recorded` fact via `POST {hub}/api/fleet/events` — reports retries-exhausted, fenced by the held lease's own epoch                                                                                                                                                                                                                                                                                                                                           |
  | `POST /_drive/decide` `{chunk_id, choice?}`                                                              | `POST {hub}/api/fleet/chunks/{id}/decisions` — a runner-config gate decision; `choice` is cosmetic (not part of the wire submission)                                                                                                                                                                                                                                                                                                                                               |
  | `POST /_drive/ask` `{chunk_id, question, options?, harness_id?}`                                         | Pushes a `question.asked` fact via `POST {hub}/api/fleet/events`, minting a pollable question hub-side; returns the minted `question_id`. `harness_id` defaults to the Claude Code compatibility value when omitted                                                                                                                                                                                                                                                                |
  | `POST /_drive/poll-answer` `{question_id}`                                                               | `GET {hub}/api/fleet/questions/{id}` — the runner's answer poll                                                                                                                                                                                                                                                                                                                                                                                                                    |
  | `POST /_drive/push-transcript` `{chunk_id, segment_id?, turns?, final?, record_truncated?, harness_id?}` | Pushes one transcript segment record via `POST {hub}/api/fleet/transcripts` — the transcript lane's own push, distinct from `/events`; `turns` defaults to one placeholder turn. `harness_id` defaults to the Claude Code compatibility value when omitted                                                                                                                                                                                                                         |
  | `POST /_drive/pause` `{by?, reason?}`                                                                    | Pushes a runner-scoped `runner.locally_paused` fact via `POST {hub}/api/fleet/events` (no `chunk_id`)                                                                                                                                                                                                                                                                                                                                                                              |
  | `POST /_drive/resume` `{by?}`                                                                            | Pushes a runner-scoped `runner.locally_resumed` fact via `POST {hub}/api/fleet/events` (no `chunk_id`)                                                                                                                                                                                                                                                                                                                                                                             |
  | `POST /_drive/report-event` `{severity, kind, message, chunk_id?, lease_id?, node_name?, detail?}`       | Pushes an `event.recorded` operational-event fact via `POST {hub}/api/fleet/events`; `chunk_id` optional — a runner-scoped event names none                                                                                                                                                                                                                                                                                                                                        |
  | `POST /_drive/report-external-usage` `{slug, sampled_at, windows?, name?, raw_slug?}`                    | Pushes an `external_subscription_usage.sampled` fact via `POST {hub}/api/fleet/events`, naming an arbitrary declared subscription's `slug` without waiting on a real runner's sampling cadence — runner-scoped, no `chunk_id`. `raw_slug` is the malformed-slug lever: it replaces `slug` unnarrowed so a test can prove the hub's intake rejects a shape this drive plane would never produce                                                                                     |
  | `POST /_drive/report-external-usage-miss` `{slug, missed_at, reason, name?, raw_slug?}`                  | Pushes an `external_subscription_usage.missed` fact via `POST {hub}/api/fleet/events`, the miss-half sibling of `/_drive/report-external-usage` — same runner-scoped, no-`chunk_id`, `raw_slug`-levered shape. `reason` is the sampler's own closed-set miss reason (e.g. `"credential_lapsed"`) — never a token, a refresh token, or a path                                                                                                                                       |
  | `POST /_drive/reset`                                                                                     | Drop held leases + clear levers                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

- **Levers** (`/_levers`): the same catalog/arm/clear/reset shape as the mock hub.

Drive calls report the hub's body unchanged, including typed problems, unknown types, and legacy responses without a
type. Their `headers` include only `content-type`, `www-authenticate`, and `retry-after` when present. Refused claims
additionally expose `refusal`: `terminal`, `dependency`, `incompatible`, `conflict`, `paused`, or `unexpected`. Claim
classification requires a known problem type and a valid denial body on a non-2xx, non-5xx response; it does not require
the HTTP status to match the body's status or the type's usual status. Legacy bodies, unknown types, and malformed
denial bodies are unexpected. Registration, peeks, chunk and question reads, and runner pause/resume also expose
`refusal` on HTTP errors: `identity`, `version`, or `unexpected`. These require the matching status and problem type
(401 for identity, 409 for version) and a valid body; otherwise they are unexpected. Success clears the previous
observation. The tokenless matched-peek control drives an actual identity refusal rather than synthesizing a hub
response.

## Lever surface (`/_levers`)

| Lever               | Effect on the hub-under-test                                                                                                                                                                             |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `delay` `{ms}`      | Sleep before the next outbound call                                                                                                                                                                      |
| `drop_ack`          | Submit the completion, then discard the hub's ack — the driver does not advance (the hub applied it, the ack was "lost")                                                                                 |
| `conflicting_fact`  | Submit a completion naming the wrong `from_node_id` — a conflicting fact the hub rejects                                                                                                                 |
| `unreachable`       | Claim then never complete — vanish *mid-lease*, leaving the hub a claimed-but-unfinished chunk to reap                                                                                                   |
| `replay`            | Submit the same completion twice — the hub must apply it once (epoch-idempotent, D-090)                                                                                                                  |
| `stale_epoch`       | Submit a completion with a stale (held-epoch − 1) fence — the zombie the hub fences out over the wire (D-007)                                                                                            |
| `stale_route_token` | Submit a completion carrying a wrong route capability token — neither the held claim's own token nor any token the hub minted for this chunk — driving the hub's route-token check without a real runner |
| `omit_route_token`  | Submit a completion carrying no route capability token at all — the pre-route-token-runner / dropped-field case `route_token_mode=warn` must absorb and `enforce` must reject                            |

## Architecture

- `domain/` — dependency-free core (`bzh:domain-core`): the `IHubGateway` seam, the held lease + drive bodies, the lever
  vocabulary, and `MockRunnerService` (the driving rules).
- `internal/` — the httpx binding of the gateway (`bzh:dependency-inversion`).
- `api/` — the runner-mirror + `/_drive` + `/_levers` routers (`bzh:controller-read-only`).
- `app.py` — the composition root (`bzh:dependency-injection`), which owns the `httpx.Client` to the hub (tests inject a
  gateway over an in-process hub instead).

Owns `tests/test_mock_runner.py` — the driver against an in-process mock hub, covering the happy path and every lever
(`blizzard-mock:unit-test`).
