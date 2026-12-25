---
name: t3-usage
description: Check current T3 Code subscription usage limits, append hourly local JSONL snapshots, or render daily Markdown/JSON usage summaries (including agent-diary KST windows). Use when asked about remaining AI subscription quota, T3 Code usage limits, or daily usage summaries.
---

# T3 Code Subscription Usage Limits (`t3-tools usage`)

Use this skill to inspect, record, or summarize non-sensitive subscription usage limits from T3 Code across connected providers (Codex, Claude, Antigravity, etc.).

## How to Invoke

Prefer `t3-tools` if available on `PATH`; otherwise invoke via `mise` against the `t3-tools` repository:

```sh
# Preferred (from any workspace when t3-tools is on PATH)
t3-tools usage show
t3-tools usage show --format json
t3-tools usage show --refresh          # re-read stale providers live through their own CLIs
t3-tools usage record
t3-tools usage summary --hourly
t3-tools usage summary --date 2026-12-22 --window diary --hourly --format json

# Via mise (inside t3-tools repo, or from any workspace if globally included)
mise run t3-tools:usage:show
mise run t3-tools:usage:record
mise run t3-tools:usage:summary -- --hourly
```

## Subcommands & Key Flags

- **`show`** — Read-only current snapshot.
  - `--format markdown|json` (prefer `--format json` when programmatically inspecting values)
  - `--source auto|cli|cache` (default `auto`: tries `t3 usage limits`, falls back to `T3CODE_HOME/caches/*.json`, default `~/.t3/caches/*.json`)
  - `--stale-minutes <N>` (default `90`)
  - `--include-disabled`
  - `--refresh [stale|all]` — Query `claude`, `codex`, and `agy` for live quota (`stale`, the default, only re-reads stale providers). No model runs. Also works on `record`.
- **`record`** — Appends one JSONL snapshot to the local user state directory outside Git (`%LOCALAPPDATA%\t3-tools\usage` on Windows, `~/Library/Application Support/t3-tools/usage` on macOS unless `XDG_STATE_HOME` is set, `${XDG_STATE_HOME:-~/.local/state}/t3-tools/usage` on Linux; overridable via `--log-dir` or `T3_TOOLS_USAGE_LOG_DIR`).
  - `--skip-if-unchanged` — Skip writing if all providers have the same `checkedAt` as the previous snapshot
  - `--dry-run` — Print the snapshot JSON without writing
  - `--format text|json`
- **`summary`** — Aggregates recorded JSONL snapshots into a Markdown or JSON report.
  - `--date YYYY-MM-DD` — Target date (default: KST 09:00 cutoff — before 09:00 KST targets yesterday, else today)
  - `--window diary|day` — `diary` (default): `06:00–next day 06:00 KST`; `day`: `00:00–24:00 KST`
  - `--hourly` — Include hourly breakdown table (`*` marks stale cache entries)
  - `--format markdown|json`

## Operational Rules & Caveats

1. **Refresh stale data**: when a provider you need is `stale`, rerun with `--refresh` before reporting or acting on its numbers. `show` does not save the result (`record --refresh` does). A `refreshError` means the old numbers are still in place: say so.
2. **Cache freshness**: Neither `t3 usage limits` nor reading local cache triggers a remote provider API poll. When T3 Code has been closed or idle without an active client lease, `checkedAt` may lag behind `recordedAt`. Always inspect `stale`, `ageMinutes`, and `lastCheckedAt` before concluding usage did not change.
3. **Privacy**: The tool strictly whitelists non-sensitive fields and never reads or prints auth tokens, emails, credentials, or workspace IDs. Do not manually read raw `T3CODE_HOME/caches/*.json` (`~/.t3/caches/*.json`) files to bypass the tool.
4. **Never auto-edit diary files**: `summary` prints Markdown to `stdout` only; only insert it into a diary if the user explicitly asks to edit that file.
