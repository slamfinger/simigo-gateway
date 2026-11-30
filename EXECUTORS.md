# Gateway executors

The gateway owns task authorization, isolated worktrees, outer macOS sandboxing, predefined checks, evidence collection, and GitHub reporting. The selected executor only performs the task inside the gateway-created worktree.

## Qoder

Keep `executor.kind` set to `qoder` and set `QODER_PERSONAL_ACCESS_TOKEN` in the environment of the gateway service. The gateway creates a private per-run `QODER_CONFIG_DIR`; it does not mount or expose the interactive Qoder user configuration directory to the agent. Generate and rotate the PAT through Qoder's account integrations page.

The gateway intentionally fails closed when the PAT environment variable is absent. It does not fall back to reading an interactive login directory because that directory contains authentication state.

## Codex — personal ChatGPT login

Set `executor.kind` to `codex` and `executor.binary` to the absolute path of the Codex CLI. **Do not set `CODEX_API_KEY`.** The executor reuses the existing ChatGPT login from the Codex CLI's file-based credential cache.

By default, the source login is read from `~/.codex/auth.json`. To use another Codex home, set `CODEX_HOME` in the gateway service environment. The source `auth.json` must be a regular file with private permissions (no group/other access; typically `0600`). The gateway runs `codex login status` and requires the status to say `Logged in using ChatGPT`; API-key-only authentication is rejected.

If the current Codex login uses the OS keyring rather than file storage, switch the Codex CLI credential store to `file` and sign in once with the same personal ChatGPT account:

```toml
# ~/.codex/config.toml
cli_auth_credentials_store = "file"
```

Then run `codex login` and complete the normal ChatGPT browser sign-in. This does not switch to API billing; it keeps the same personal ChatGPT account login.

For each task the gateway:
1. Copies only `auth.json` into a private per-run `CODEX_HOME` (mode `0700` directory, mode `0600` file) and writes a minimal temporary `config.toml`.
2. Uses Codex's named permission profile API. The `gateway-workspace` profile extends `:workspace`, denies `:root`, and allows only `:minimal` system reads plus the task workspace and temporary directory. Thus the Codex parent process can read its temporary login cache, while model-generated tool commands cannot read that cache or other host files.
3. Runs the non-interactive CLI with JSONL output, stdin prompt, and `--ephemeral`.
4. Copies a refreshed auth cache back only when the original source file has not changed concurrently (compare-and-swap). If another Codex process changed it, the gateway refuses to overwrite that newer login state.

This requires a Codex CLI version that supports named permission profiles (`default_permissions` and `[permissions]`). The generated config uses `--strict-config` and fails closed if the installed CLI does not recognize the profile. The macOS outer gateway sandbox grants the Codex parent access to the per-run home; Codex's own nested permission profile denies the home to model-generated commands. Run the real sandbox read-denial smoke test on the target Mac before enabling unattended tasks.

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

The `config_dir` field remains accepted for configuration compatibility. Codex uses a private per-run `CODEX_HOME`; Qoder uses a private per-run `QODER_CONFIG_DIR`. Do not put credentials in repository config, Issue bodies, task prompts, or logs.

## Security notes

- Treat the source `~/.codex/auth.json` as a password. Do not commit it, paste it into tickets, or expose it to agent tools.
- The temporary Codex auth file is visible to the trusted Codex parent process only; the named Codex permission profile denies model-generated commands access to the filesystem root and therefore to that file.
- The gateway never puts the personal Codex refresh/access token in the task prompt or shell environment. Codex is responsible for its normal ChatGPT session refresh.
- Do not put `QODER_PERSONAL_ACCESS_TOKEN` in repository config, Issue bodies, task prompts, or logs.
- Predefined checks run with a separate clean environment and no network access.
