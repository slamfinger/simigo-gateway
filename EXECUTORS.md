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

Complete the normal ChatGPT browser sign-in. The gateway then verifies `codex login status` and requires the status to identify ChatGPT login. Codex's file credential store refreshes ChatGPT tokens during use, and the permanent cache survives gateway restarts.

## Isolation and execution

For each task the gateway:
1. Uses the same permanent `CODEX_HOME` and `auth.json`. The only per-task state is the normal ephemeral Codex conversation and task evidence.
2. Uses Codex's named permission profile API. The profile extends `:workspace` and explicitly denies the absolute path of the persistent gateway Codex home to model-generated tool commands. The trusted Codex parent process can read and refresh its credential file; commands it launches cannot read that directory.
3. Runs the non-interactive CLI with JSONL output, stdin prompt, `--ephemeral`, and `--strict-config`. The gateway's outer macOS sandbox also limits reads/writes to the task worktree, runtime evidence, system paths, and the persistent Codex home needed by the parent process.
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
