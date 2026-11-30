# Gateway executors

The gateway owns task authorization, isolated worktrees, outer macOS sandboxing, predefined checks, evidence collection, and GitHub reporting. The selected executor only performs the task inside the gateway-created worktree.

## Qoder

Keep `executor.kind` set to `qoder` and set `QODER_PERSONAL_ACCESS_TOKEN` in the environment of the gateway service. The gateway creates a private per-run `QODER_CONFIG_DIR`; it does not mount or expose the interactive Qoder user configuration directory to the agent. Generate and rotate the PAT through Qoder's account integrations page.

The gateway intentionally fails closed when the PAT environment variable is absent. It does not fall back to reading an interactive login directory because that directory contains authentication state.

## Codex

Set `executor.kind` to `codex`, set `executor.binary` to the absolute path of the Codex CLI, and provide `CODEX_API_KEY` in the gateway service environment.

The gateway uses the non-interactive CLI form:

```sh
codex exec --json --cd <worktree> --sandbox workspace-write --ephemeral -
```

The prompt is sent over stdin. Every run gets a private temporary `CODEX_HOME` with a shell-environment policy that excludes `CODEX_API_KEY`, `OPENAI_API_KEY`, and other gateway credentials from model-generated child commands. No user's `~/.codex` directory or ChatGPT OAuth credential file is mounted into the agent sandbox.

This Codex executor intentionally uses API-key authentication for unattended gateway runs. It does not reuse a personal interactive Codex login. API usage and billing follow the API key's OpenAI project.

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

The `config_dir` field remains accepted for configuration compatibility, but Qoder and Codex task processes use per-run private configuration directories instead. Do not put credentials in project files or task bodies.

## Security notes

- Use a dedicated API key with the smallest available project permissions and rotate it if it is exposed.
- Do not put `CODEX_API_KEY` or `QODER_PERSONAL_ACCESS_TOKEN` in the repository config, Issue body, task prompt, or logs.
- Codex's own `workspace-write` sandbox is nested inside the gateway's macOS sandbox. The gateway still verifies the final worktree diff and applies its own path policy.
- Predefined checks run with a separate clean environment and no network access.
