# t3-tools

Personal monorepo of CLI tools (`tools/`) and Agent Skills (`skills/`) orchestrated with [`mise`](https://mise.jdx.dev/).

## Catalog

### Tools

| Toolset | Description | `mise` tasks | Docs |
| --- | --- | --- | --- |
| `usage` | Track T3 Code subscription usage limits (hourly local JSONL logs + daily Markdown/JSON summaries) | `t3-tools:usage`, `t3-tools:usage:show`, `t3-tools:usage:record`, `t3-tools:usage:summary`, `t3-tools:usage:test` | [tools/usage/README.md](tools/usage/README.md) |
| `route` | Routing inputs for delegating agent work: quota with pace, subscription plans per provider, available models, a shared log of past delegation outcomes (quota spent, token counts, 1–5 ratings); interactive plan setup | `t3-tools:route`, `t3-tools:route:inputs`, `t3-tools:route:setup`, `t3-tools:route:plan`, `t3-tools:route:model`, `t3-tools:route:confirm`, `t3-tools:route:outcome`, `t3-tools:route:test` | [tools/route/README.md](tools/route/README.md) |

### Skills

| Skill | Purpose | File |
| --- | --- | --- |
| `t3-usage` | Guides agents on checking current T3 subscription usage limits, recording hourly snapshots, and generating daily summaries | [skills/t3-usage/SKILL.md](skills/t3-usage/SKILL.md) |
| `agent-model-routing` | Guides agents on choosing provider, model, and effort before delegating to subagents (via `t3-tools route inputs`), recording each delegation's spend and rating, and on asking the user when a plan is unknown, confidence is low, or the pick is a flagship or high-effort high-tier model | [skills/agent-model-routing/SKILL.md](skills/agent-model-routing/SKILL.md) |

## Prerequisites & Setup

Requires [`mise`](https://mise.jdx.dev/). From the repository root:

```sh
mise trust
mise install
mise tasks ls
```

Run validation and all tool tests:

```sh
mise run t3-tools:validate
```

## Running Tools via `mise`

All tools expose colon-namespaced tasks (`t3-tools:<tool>:<action>`), automatically discovered from `tools/*/mise.tasks.toml`:

```sh
# Show current T3 subscription usage limits (read-only)
mise run t3-tools:usage:show

# Record one snapshot into local user state dir (outside Git)
mise run t3-tools:usage:record

# Print daily summary (compatible with agent-diary KST 09:00 cutoff & 06:00-06:00 window)
mise run t3-tools:usage:summary -- --hourly
mise run t3-tools:usage:summary -- --date 2026-12-22 --window diary --hourly
mise run t3-tools:usage:summary -- --format json
```

Pass CLI arguments to any `mise` task after `--`. All `t3-tools:*` tasks use `quiet = true` and `raw = true` so stdout stays clean for piping and JSON parsing.

## Running From Any Workspace (`t3-tools` Dispatcher)

`bin/t3-tools` (POSIX) and `bin/t3-tools.cmd` / `bin/t3-tools.ps1` (Windows) provide a lightweight dispatcher around `mise -C <repo> run ...` that preserves the caller's working directory (`T3_TOOLS_CALLER_CWD`) and maps space-separated subcommands to `t3-tools:<tool>:<action>` tasks:

```sh
t3-tools list
t3-tools usage show
t3-tools usage record
t3-tools usage summary --hourly
t3-tools usage summary --date 2026-12-22 --format json
t3-tools route inputs
t3-tools route setup        # interactive plan setup (needs a terminal)
t3-tools route outcome stats   # past delegations: rating, quota spent, and tokens per provider/model
t3-tools validate
```

### Cross-Agent Exposure Options

This repo supports three composable ways to expose tools to agents across arbitrary workspaces. All three can be installed selectively via `scripts/install.ps1` (Windows) or `scripts/install.sh` (macOS/Linux):

| Mechanism | Command agents run | Install flag | Best for |
| --- | --- | --- | --- |
| **1. `t3-tools` launcher on `PATH`** (recommended default) | `t3-tools usage summary --hourly` | `-InstallBin` / `--bin` | Shortest ergonomic CLI; works from any directory & scheduler; always uses this repo's `mise` runtimes; preserves caller CWD |
| **2. Global `mise` task include** (`~/.config/mise/config.toml`) | `mise run t3-tools:usage:summary -- --hourly` | `-InstallMiseGlobal` / `--mise-global` | Native `mise` workflow across every workspace without an extra wrapper; each task declares its own `tools` & `{{ config_root }}` |
| **3. Agent Skills** (`~/.agents/skills/` + detected `~/.claude/skills/`, `~/.codex/skills/`, `~/.gemini/config/skills/`) | Agents auto-discover installed skills (`t3-usage`, `agent-model-routing`) | `-InstallSkills` / `--skills` | Teaches agents *when* and *how* to invoke the CLI (flags, privacy guarantees, cache-freshness caveats) without repeating prompts |

Install examples (Windows PowerShell):

```powershell
# Preview what would be installed
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallBin -InstallSkills -DryRun

# Install `t3-tools` shim into ~/.local/bin (already on PATH) and link skills
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallBin -InstallSkills

# Optional: also include t3-tools tasks in ~/.config/mise/config.toml
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallMiseGlobal
```

POSIX counterpart (macOS / Linux):

```sh
# Preview what would be installed
./scripts/install.sh --bin --skills --dry-run

# Symlink `t3-tools` into ~/.local/bin and link skills
./scripts/install.sh --bin --skills

# Optional: also include t3-tools tasks in ~/.config/mise/config.toml
./scripts/install.sh --mise-global
```

If `~/.local/bin` is not yet on your `PATH`, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile (e.g., `~/.zshrc` or `~/.bashrc`).

> Note: Installing only creates thin shims/symlinks pointing back to this repository, so `git pull` updates all tools and skills immediately.
