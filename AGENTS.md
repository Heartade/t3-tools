# t3-tools — Agent & Repository Conventions

This repository holds personal CLI toolsets (`tools/`) and Agent Skills (`skills/`) orchestrated via [`mise`](https://mise.jdx.dev/).

## Repository Layout

```text
t3-tools/
├── AGENTS.md                   # Repo conventions (this file)
├── README.md                   # Catalog, setup, mise tasks, cross-agent exposure
├── mise.toml                   # Shared runtimes + auto-include of tools/*/mise.tasks.toml
├── bin/                        # Lightweight PATH dispatcher (`t3-tools`, `t3-tools.cmd`, `t3-tools.ps1`)
├── tools/                      # Individual toolsets (one directory per toolset)
│   └── <tool>/
│       ├── mise.tasks.toml     # Namespaced mise tasks (`t3-tools:<tool>[:<action>]`)
│       ├── README.md           # Tool-specific docs, schema, caveats
│       ├── src/                # Implementation
│       └── tests/              # Automated unit tests
├── skills/                     # Standard Agent Skills (`skills/<skill-name>/SKILL.md`)
│   └── <skill>/
│       └── SKILL.md
└── scripts/                    # Installation and validation scripts
    ├── install.ps1 / install.sh
    └── validate.py
```

When two or more tools need shared code, introduce `packages/<lib>/`.

## `mise` Task Naming Convention

- Every toolset lives under `tools/<tool>/` and declares its tasks in `tools/<tool>/mise.tasks.toml`.
- Root `mise.toml` automatically loads `tools/*/mise.tasks.toml` via `[task_config] includes`.
- Task names **must** use the colon-delimited namespace:
  - `t3-tools:<tool>` — main CLI entrypoint (forwards arbitrary subcommands/flags)
  - `t3-tools:<tool>:<action>` — subcommand shortcuts (e.g., `t3-tools:usage:summary`)
  - `t3-tools:<tool>:test` — unit tests for that tool
- Set `quiet = true` and `raw = true` on CLI tasks so `--format json` and Markdown output are never polluted by `mise` line prefixes or timings.
- Declare `tools = { ... }` on tasks inside `mise.tasks.toml` and use `{{ config_root }}` (which resolves to that tool's directory `tools/<tool>/`) so tasks work both inside this repo and when included from global `mise` config.

## CLI Design Standards

1. **Non-interactive by default**: Never prompt for interactive input unless explicitly asked.
2. **Structured output**: Support `--format json` (or `--json`) on read/report commands alongside human/Markdown output. Keep `stdout` strictly for command output and `stderr` for diagnostics/errors.
3. **Predictable exit codes**: `0` on success, `1` on runtime/operational error, `2` on invalid CLI arguments. Print concise errors to `stderr` instead of uncaught tracebacks.
4. **Flag placement**: Accept shared global flags (e.g., `--log-dir`, `--t3-home`) both before and after subcommands so `mise run t3-tools:<tool>:<action> -- <flags>` works cleanly.
5. **Caller working directory**: When invoked via `bin/t3-tools`, `T3_TOOLS_CALLER_CWD` holds the caller's original working directory before `mise -C <repo>`. Resolve relative user-supplied path flags against `T3_TOOLS_CALLER_CWD` when set.
6. **External state**: Never write runtime logs, caches, or mutable user state inside this Git repository by default. Store state under the OS user data/state directory (`%LOCALAPPDATA%\t3-tools\<tool>` on Windows, `~/Library/Application Support/t3-tools/<tool>` on macOS unless `XDG_STATE_HOME` is set, `${XDG_STATE_HOME:-~/.local/state}/t3-tools/<tool>` on Linux), overridable via flag and env var.
7. **Privacy & safety**:
   - Strictly whitelist non-sensitive fields when reading external tool state/caches. Never read, log, print, or commit auth tokens, credentials, emails, secrets, workspace IDs, or raw auth payloads.
   - Refuse symlinks when reading untrusted files or appending logs.

## Agent Skill Standards (`skills/<name>/SKILL.md`)

- Follow the standard `skills/<name>/SKILL.md` layout with YAML frontmatter containing at least `name` (matching the directory name, lowercase hyphenated) and `description` (clear trigger criteria).
- Keep skills decoupled from tool internals: document the `t3-tools` / `mise` CLI commands, flags (`--format json`, etc.), and operational caveats rather than duplicating implementation logic.

## Verification Checklist

Before finishing changes to any tool or skill:

```sh
mise run t3-tools:validate
```
