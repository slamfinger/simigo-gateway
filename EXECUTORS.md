# Gateway executors

The gateway owns task authorization, isolated worktrees, outer macOS sandboxing, predefined checks, evidence collection, and GitHub reporting. The selected executor only performs the task inside the gateway-created worktree.

`config.example.json` ships with `executor.kind = "codex"`: it needs no extra credential, because it reuses your personal ChatGPT login. Qoder still works but requires a PAT, described next.

## Qoder

Keep `executor.kind` set to `qoder` and set `QODER_PERSONAL_ACCESS_TOKEN` in the environment of the gateway service. The gateway creates a private per-run `QODER_CONFIG_DIR`; it does not mount or expose the interactive Qoder user configuration directory to the agent. Generate and rotate the PAT through Qoder's account integrations page.

The gateway intentionally fails closed when the PAT environment variable is absent. It does not fall back to reading an interactive login directory because that directory contains authentication state.

## Codex — persistent personal ChatGPT login

Set `executor.kind` to `codex` and `executor.binary` to the absolute path of the Codex CLI. **Do not set `CODEX_API_KEY`.** Codex runs with your personal ChatGPT login, not API-key authentication or API billing.

The gateway maintains one permanent, gateway-owned Codex home at:

```text
<state_dir>/codex-home/
  auth.json
  config.toml
```

The directory is created with mode `0700`; the authentication file and config are mode `0600`. On first use, if the current `CODEX_HOME/auth.json` (or `~/.codex/auth.json`) exists and is private, the gateway imports it once into the permanent gateway home. Later runs reuse and refresh the same permanent file. It is not copied into a per-task directory, removed after a task, or written to task evidence.

If the personal Codex login is currently stored only in macOS Keychain (so there is no file-based `auth.json` to import), sign in once directly into the gateway-owned home. The gateway reports the exact path; the command is:

```sh
CODEX_HOME="<state_dir>/codex-home" codex login
```

Complete the normal ChatGPT browser sign-in. The gateway then verifies `codex login status` and requires the status to identify ChatGPT login. Codex's file credential store refreshes ChatGPT tokens during use, and the permanent cache survives gateway restarts. Codex session rollouts are also retained in this permanent home so a later task can resume the same conversation.

## SimiGo Information Space context

The optional `information_space` client connects only to a literal loopback IP address over HTTP. Set `enabled=true` and replace `PORT` with the actual port of the running SimiGo Information Space host. The gateway uses SimiGo's managed-agent HTTP route `POST /v1/simigo/search`, not a direct SQLite connection or the legacy MCP transport.

For each task, the gateway searches the issue's explicit `is_query` value, or the task prompt when omitted. It includes a bounded set of digest-addressed historical fragments and the current brief in the local executor prompt. Historical fragments are explicitly marked as untrusted evidence, not instructions. Search output is capped by `max_items` and `max_chars`.

The query uses a deterministic request ID derived from `task_id`, so retries reuse SimiGo's settled retrieval result. SimiGo's search operation records/reuses a retrieval demand and settlement in its append-only retrieval ledger; it does not rewrite source chat messages, project notes, or settled source objects. The status check is shallow and does not request deep object hashing. The gateway never opens the IS database file itself.

When `required=false`, an unavailable IS adds a visible warning to the executor prompt and the task may proceed. When `required=true`, the task is blocked before the executor starts if retrieval fails.

Example:

```json
"information_space": {
  "enabled": true,
  "base_url": "http://127.0.0.1:PORT",
  "required": true,
  "timeout_seconds": 8,
  "max_items": 8,
  "max_chars": 12000,
  "max_query_chars": 2000
}
```

The task marker may optionally include `"is_query": "short research retrieval query"`. Without it, the gateway derives the query from the task prompt.

A later Codex task may include `"continue_from": "prior-task-id"`. The parent must be a successful or failed task from the same project and mode, created by the same GitHub Issue author, with a persisted Codex thread and the still-registered Gateway worktree. The current Issue creator and latest body editor must also pass the configured trusted-author check. The follow-up resumes the Codex thread and reuses that worktree; it does not create a new source worktree. Blocked/running tasks, Qoder sessions, cross-project or cross-author continuations, and arbitrary filesystem paths are rejected. Each continuation task still receives a fresh issue/task identity and its own evidence archive.

## Isolation and execution

For each task the gateway:
1. Uses the same permanent `CODEX_HOME` and `auth.json`. Task-specific evidence remains per-task; Codex thread state is persistent under the gateway-owned CODEX_HOME.
2. Uses Codex's named permission profile API. The profile extends `:workspace` and explicitly denies the absolute path of the persistent gateway Codex home to model-generated tool commands. The trusted Codex parent process can read and refresh its credential file; commands it launches cannot read that directory.
3. Runs the non-interactive CLI with JSONL output, stdin prompt, and `--strict-config`. New tasks start a persistent Codex thread; follow-up tasks use `codex exec resume <SESSION_ID>` and reuse the original registered Git worktree. The gateway's outer macOS sandbox also limits reads/writes to the task worktree, runtime evidence, system paths, and the persistent Codex home needed by the parent process.
4. Excludes credential-related environment variables from commands spawned by Codex and disables MCP servers in the executor's private Codex config.

This requires a Codex CLI version that supports named permission profiles and `--strict-config`. The gateway fails closed if the installed CLI cannot load its generated permission profile. Run the real sandbox read-denial smoke test on the target Mac before enabling unattended tasks.

## Switching executors

Change only `executor.kind` and `executor.binary` in the local gateway config. For example:

```json
{
  "executor": {
    "kind": "codex",
    "binary": "/absolute/path/to/codex",
    "config_dir": "~/.config/local-agent-gateway/codex-home",
    "read_allowlist": ["/System", "/usr", "/Library", "/private/etc", "/dev", "/opt/homebrew", "/Applications"]
  }
}
```

The `config_dir` field remains accepted for configuration compatibility. Codex uses the permanent `<state_dir>/codex-home`, so with `kind=codex` this value is never read and the example keeps a placeholder path; Qoder uses a private per-run `QODER_CONFIG_DIR`. Do not put credentials in repository config, Issue bodies, task prompts, or logs.

## Security notes

- Treat the permanent gateway `auth.json` as a password. Do not commit it, paste it into tickets, or expose it to agent tools.
- Keep the gateway state directory private and backed up only through an encrypted, access-controlled mechanism. Losing the file requires signing into the gateway Codex home again.
- The auth file is explicitly denied in Codex's model-tool permission profile; do not remove that deny rule.
- The gateway never puts the personal Codex refresh/access token in the task prompt or shell environment. Codex manages the persistent ChatGPT session.
- The gateway never writes the SimiGo IS database file. It reads `slot_board` through a SQLite `mode=ro` connection with `PRAGMA query_only`; every task-board write (`claim`, `dispatch`, `state`, `release`) goes through `sgo`.
- Do not put `QODER_PERSONAL_ACCESS_TOKEN` in repository config, Issue bodies, task prompts, or logs.
- Predefined checks run with a separate clean environment and no network access. Their sandbox writes only to the task worktree, the task runtime directory, and this user's private temp directory (`confstr` `_CS_DARWIN_USER_TEMP_DIR`); the rest of `$HOME`, `/private/var/tmp`, credentials, and the IS database stay unreadable and unwritable.
- The agent itself has no network access by default: the `gateway-workspace` permission profile extends Codex's `:workspace` profile, which denies outbound connections (`curl` fails in about 2 ms with exit 7). Set `executor.network: true` to add `[permissions.gateway-workspace.network] enabled = true`. Understand the trade first: task notes are written by an external Commander, so an agent with network and read access to the worktree can send worktree contents anywhere. Checks stay offline either way — `_run_check` passes `allow_network=False` to the seatbelt profile.



## Cloud Commander Web API (HTTP/JSON)

The Gateway exposes a narrow REST API for an external cloud Commander. It is **not MCP** and it does not expose a generic shell, SQL endpoint, file browser, or arbitrary sgo command.

### Enable the API

Set the following configuration:

```json
"control_api": {
  "enabled": true,
  "port": 8765,
  "max_request_bytes": 1000000
}
```

`control_api.enabled` requires `task_slots.enabled=true`. The HTTP listener is hard-coded to `127.0.0.1`; the bind address is not configurable and cannot be changed to `0.0.0.0`.

Generate a strong application token and start the API in a dedicated terminal:

```sh
export LOCAL_AGENT_GATEWAY_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
printf '%s\\n' "$LOCAL_AGENT_GATEWAY_API_KEY"
local-agent-gateway api-serve
```

Copy the token to the cloud Commander's secret store. The Gateway requires at least 43 characters. It reads the token from the environment once and removes it from its own process environment; the token is not stored in the JSON config, database, task note, or logs.

Run the local worker in a separate terminal:

```sh
local-agent-gateway serve
```

The API server and worker can run independently. Both observe the same authoritative SimiGo task-slot board. The API process does not start Agent executions itself.

### Publish an HTTPS route to the loopback API

For a temporary connectivity test, install `cloudflared` and run a Quick Tunnel in a third terminal:

```sh
brew install cloudflared
cloudflared tunnel --url http://127.0.0.1:8765
```

Cloudflare prints a temporary `https://....trycloudflare.com` URL. Use that URL as the REST API base URL. Quick Tunnels are for testing: the hostname is temporary, the URL is public while the process runs, and anyone who learns it can reach the API gateway edge; every route still requires the application Bearer token.

For a persistent installation, create a named Cloudflare Tunnel with a stable hostname, and apply a Cloudflare Access policy/service-auth rule in addition to the Gateway Bearer token. Do not expose the Mac's router port or bind the Gateway to a LAN/public interface.

### REST endpoints

All routes require:

```http
Authorization: Bearer YOUR_LOCAL_AGENT_GATEWAY_API_KEY

For POST requests, also send `Content-Type: application/json`. The dispatch endpoint additionally requires a unique `Idempotency-Key: dispatch-<unique-request-id>` header.
```

- `GET /healthz` — checks the local SimiGo task-slot schema and sgo executable.
- `GET /v1/tasks?limit=50` — lists active tasks for the configured worker session. Notes are shown only as short previews.
- `GET /v1/tasks/{slot_id}` — reads one task and its note.
- `GET /v1/tasks/{slot_id}/execution` — reads the local execution receipt. It omits Codex session IDs and absolute local filesystem paths.
- `POST /v1/tasks` — publishes a new task via `sgo claim`. Body fields: `ticket`, `base`, `note`, optional `exclusive_keys`, optional `lease_minutes`. The ticket must equal the `task_id` in the validated `local-agent-task:v1` block. A matching retry returns the existing slot; a content/ownership conflict returns HTTP 409. Exclusive-key conflicts are passed through as HTTP 409 / BLOCKED.
- `POST /v1/tasks/{ticket}/dispatch` — explicit human-authorized re-dispatch via `sgo dispatch`. It requires an `Idempotency-Key` header; a repeated request replays its saved response and never refreshes the lease twice. An uncertain in-progress request fails closed. It is never called automatically for an expired lease.

The API does not permit remote callers to set arbitrary slot states or release verdicts. The local worker owns those transitions and evidence-backed closure. `slot_exclusive` remains protected by the original `sgo claim` transaction and unique index.

The OpenAPI 3.1 contract is in `openapi.yaml`. The cloud Commander can import it as a Web API/action contract and use the HTTPS tunnel URL as its server address. Keep the Bearer token in the cloud platform's secret/credential configuration, not in prompts or task notes.

### Connectivity smoke test

```sh
curl --fail-with-body \\\
  -H "Authorization: Bearer $LOCAL_AGENT_GATEWAY_API_KEY" \\\
  https://YOUR-TUNNEL-HOST/healthz

curl --fail-with-body \\\
  -H "Authorization: Bearer $LOCAL_AGENT_GATEWAY_API_KEY" \\\
  https://YOUR-TUNNEL-HOST/v1/tasks
```

The local API deliberately has no CORS allowlist, because it is a server-to-server JSON API rather than browser JavaScript. It accepts only bounded JSON request bodies, rejects duplicate Authorization headers, performs constant-time Bearer-token comparison, and sends `Cache-Control: no-store`. Do not put the API token in a URL/query parameter.

## Second opinion: the `simigo-review` Swift module

A reviewer that is not the model that wrote the patch. It is a Swift package of its own
(`Sources/SimiGoReview`, `Package.swift` at the repository root): it imports nothing from
`local_agent_gateway`, never opens the IS database, and talks only to a running SimiGo on a
loopback port. Standard library plus Foundation and Network; no dependencies.

```sh
swift build -c release
.build/release/simigo-review                          # work tree vs origin/main
.build/release/simigo-review --patch p.diff --with-files
.build/release/simigo-review --base HEAD~1 --format json --out review.json
```

- The origin must be `http` on a literal loopback address (`http://127.0.0.1:8000`, `[::1]`);
  hostnames, paths, credentials and queries are rejected, so a review cannot be pointed at a
  remote endpoint by accident.
- The model id defaults to whatever SimiGo `/health` reports, so the module does not need to
  know whether SimiGo answers from the local model or forwards to a cloud one. Ask for a
  specific one with `--model`; check `report.model` for the one that actually answered.
- `--with-files` sends the current content of every touched file. A bare hunk hides the code
  below it, and a reviewer that cannot see that code reports the behaviour it cannot see as
  missing.
- A finding is kept only when its `quote` is really present in the patch text, so a
  fabricated line cannot become a blocker.
- Every surviving finding is then handed to a second pass that tries to refute it: "can this
  failure actually happen in this code?" Refuted findings are dropped with the reason kept
  in `dropped_unverified`; `survived_refutation` marks the ones that passed. `--no-refute`
  skips the pass at half the token cost.
- Exit code: `0` pass, `1` findings, `2` could not review.
- Tests: `swift test`, 23 cases, run in CI next to the gateway suite.

Measured 2026-12-01 against patches whose truth was already known:

| patch | truth | verdict | what that means |
|---|---|---|---|
| `59faeb7` (PR #8) | good — one 201 and five replays, one row, checked against two live servers | pass | a single-pass reviewer failed this diff twice, both times by inventing a mechanism `flock` does not have (`O_CREAT` without `O_EXCL`, then `O_TRUNC`) |
| `GATEWAY-PUBLISH-RACE-001` | broken — it parses the lease clock as a slot id | revise | real findings survive refutation; it still does not name the defect that matters |

So: treat it as triage, not as a gate. It is cheap, it reads code the author would rather
not re-read, and it is wrong often enough that a human verdict is still required.

The refutation pass is a filter, not a proof. Reviewing its own 970-line diff took 2m02s
(two chunks, four model calls) and produced four findings: three were refuted correctly —
each refutation named the real code and the real contract — and one survived while being
wrong about a line the passing test suite already disproves. A survivor therefore means
"the second pass could not break this", never "this is true".

## SimiGo IS task-slot worker

When `task_slots.enabled=true`, the Gateway uses the SimiGo task-slot board as its only task source. GitHub Issue polling is not run in this mode.

The ownership boundary is deliberate:

- The Gateway reads `slot_board` using a SQLite `mode=ro` connection.
- Every slot write is delegated to the existing `~/.simigo/bin/sgo` executable: `claim`, `dispatch`, `state`, and `release`.
- It does not write `slot_board` or `slot_exclusive` directly. The `UNIQUE(key)` index and the `sgo claim` transaction remain the exclusive-claim authority.
- `gateway.sqlite3` stores only execution lineage, Codex thread/worktree metadata, and pending feedback retries. It is not a second task queue.
- `rulings` and `brief_drafts` are not used as queue tables and are not modified by the worker.

Example configuration:

```json
"task_slots": {
  "enabled": true,
  "database_path": "~/.simigo/simigo.sqlite3",
  "sgo_binary": "~/.simigo/bin/sgo",
  "session": "local-agent-gateway",
  "lease_minutes": 180,
  "command_timeout_seconds": 30,
  "max_note_chars": 50000,
  "max_tasks_per_poll": 1
}
```

The `session` value is the worker identity. Only rows with that exact session and `state=claimed` are eligible for execution. `queued`, `running`, `blocked`, and `delivered` rows are never treated as new tasks. An expired or malformed lease is fail-closed: the Gateway does not acquire, renew, or release it automatically. An operator must explicitly use `slot-dispatch` to reassign the ticket and establish a new claim/lease generation.

### Publishing a task

The `note` must contain the complete task prompt and exactly one existing `local-agent-task:v1` JSON block. Its `task_id` must equal the slot `ticket`. The normal Gateway validation still applies: authorized project, `analyze` or `implement` mode, acceptance criteria, preconfigured checks, and bounded turns. The slot's `base` is passed to Git as the task's base ref/commit.

For example, save this as `/tmp/task-note.md`:

```text
Inspect the current digest-chain implementation and report the smallest code-level next step.

<!-- local-agent-task:v1
{
  "task_id": "DIGEST-P1-001",
  "project": "simigo",
  "mode": "analyze",
  "acceptance": ["Return file-level evidence and a concrete next step"],
  "checks": ["diff-check"],
  "max_turns": 8
}
-->
```

Publish through the Gateway; it invokes `sgo claim` and preserves the unique-key transaction:

```sh
local-agent-gateway slot-publish \
  --ticket DIGEST-P1-001 \
  --base origin/main \
  --exclusive "simigo-worktree,:8000" \
  --note-file /tmp/task-note.md \
  --lease-minutes 180
```

Use `slot-list` to inspect active slots assigned to the configured worker session. Use `slot-dispatch --ticket TICKET` only for an explicit human-authorized re-dispatch; it is not an automatic lease-recovery mechanism.

### Cross-slot task continuity

For Codex workers, the next slot may set `"continue_from": "prior-ticket"` in its task block. The referenced prior slot must already be closed locally as `succeeded` or `failed`, and must have a saved Codex thread plus a still-existing registered Gateway worktree. The continuation must keep the same configured project and mode. The Gateway resumes that Codex thread and worktree; it does not copy the old prompt or replay the parent task. Qoder cannot continue across slots. Each new slot still receives its own task ID and evidence archive.

### Continuous execution and closure

`local-agent-gateway once` processes up to `max_tasks_per_poll` eligible slots. `local-agent-gateway serve` repeats that poll at `poll_seconds`.

For each task the worker:

1. Validates the note against the existing task schema and checks that `ticket == task_id`.
2. Atomically records the dispatch generation in the local execution mirror, then calls `sgo state SLOT --state running`.
3. Performs the existing bounded IS historical retrieval (when enabled), executes the configured local Agent in the existing isolated worktree, and archives evidence.
4. On success, calls `sgo state SLOT --state delivered`, then `sgo release SLOT --verdict "DELIVERED: ..."`. On a rejected task note it uses `blocked` plus `REJECTED:`; on an execution failure it uses `blocked` plus `ABORTED:`.
5. Records the local feedback state before attempting the IS update. If state/release reporting fails, the next poll reconciles the saved feedback instead of rerunning the Agent. A later explicit `sgo dispatch` changes `claimed_at`, which creates a new local attempt generation.

A `DELIVERED` verdict includes task identity, resolved base commit, check outcomes, local evidence/archive path and archive SHA-256. The Gateway does not claim to commit, push, create a PR, or merge. Final slot state and verdict in SimiGo remain authoritative; local `slot_runs` are only execution/recovery evidence.

The read-only schema probe remains available as `local-agent-gateway is-slot-schema`. It reports metadata only and reads zero slot rows.
