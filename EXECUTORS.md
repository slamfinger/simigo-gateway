# Gateway executors

The gateway owns task authorization, isolated worktrees, outer macOS sandboxing, predefined checks, evidence collection, and GitHub reporting. The selected executor only performs the task inside the gateway-created worktree.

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

The `config_dir` field remains accepted for configuration compatibility. Codex uses the permanent `<state_dir>/codex-home`; Qoder uses a private per-run `QODER_CONFIG_DIR`. Do not put credentials in repository config, Issue bodies, task prompts, or logs.

## Security notes

- Treat the permanent gateway `auth.json` as a password. Do not commit it, paste it into tickets, or expose it to agent tools.
- Keep the gateway state directory private and backed up only through an encrypted, access-controlled mechanism. Losing the file requires signing into the gateway Codex home again.
- The auth file is explicitly denied in Codex's model-tool permission profile; do not remove that deny rule.
- The gateway never puts the personal Codex refresh/access token in the task prompt or shell environment. Codex manages the persistent ChatGPT session.
- Do not put `QODER_PERSONAL_ACCESS_TOKEN` in repository config, Issue bodies, task prompts, or logs.
- Predefined checks run with a separate clean environment and no network access.


## Inspect the SimiGo task-slot schema

Before enabling task-slot dispatch, inspect the four existing Information Space surfaces using the read-only probe:

```sh
local-agent-gateway is-slot-schema
# or, for a non-default SIMIGO_HOME:
local-agent-gateway is-slot-schema --database /path/to/simigo.sqlite3
```

The probe opens `simigo.sqlite3` with SQLite `mode=ro` and `query_only`, reads only `sqlite_master` and table/index/foreign-key/trigger metadata for `slot_board`, `slot_exclusive`, `rulings`, and `brief_drafts`, and returns no task rows. It does not publish, claim, reopen, or update anything. Exit code 0 means all four surfaces exist; exit code 3 means one or more are absent; inspection errors exit 2.

This probe is intentionally separate from the current GitHub Issue task source. The Gateway must not invent slot column names, verdict values, reopen semantics, or exclusive-key behavior from table names alone. The actual DDL and unique indexes are the contract for the next slot adapter. In particular, a claim must use the authoritative unique-key transaction in `slot_exclusive`; it must not emulate exclusivity with a read-then-write check in the Gateway.
