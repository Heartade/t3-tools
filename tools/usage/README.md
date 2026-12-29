# `usage` — T3 Code Subscription Usage-Limit Tracker

Collects strictly non-sensitive subscription usage-limit snapshots from T3 Code, stores append-only hourly JSONL logs in a local user state directory outside Git, and renders daily Markdown or JSON summaries (including `agent-diary`-compatible KST windows).

- **Zero external dependencies**: Python 3.9+ standard library only.
- **Privacy-first**: Strictly whitelists non-sensitive fields (`checkedAt`, `windows`, `resetCredits`, `needsUsageAccess`, `unavailable.reason`). Never reads, logs, or prints `auth`, emails, tokens, secrets, workspace IDs, or raw auth payloads.
- **Non-destructive**: Never creates or modifies diary files.

## Commands

Via `mise` (inside `t3-tools` or when globally included):

```sh
mise run t3-tools:usage:show
mise run t3-tools:usage:show -- --format json
mise run t3-tools:usage:record
mise run t3-tools:usage:record -- --skip-if-unchanged
mise run t3-tools:usage:record -- --dry-run
mise run t3-tools:usage:summary
mise run t3-tools:usage:summary -- --date 2026-12-22 --window diary --hourly
mise run t3-tools:usage:summary -- --window day --format json
mise run t3-tools:usage:test
```

Via the `t3-tools` dispatcher (from any workspace once `bin/` is installed onto `PATH`):

```sh
t3-tools usage show
t3-tools usage record
t3-tools usage summary --hourly
```

## Log Storage Location

Logs are written as append-only JSONL partitioned by KST date (`YYYY/MM/YYYY-MM-DD.jsonl`) **outside Git**.

Resolution order:
1. `--log-dir <path>` CLI flag (relative paths resolve against caller's working directory)
2. `T3_TOOLS_USAGE_LOG_DIR` environment variable
3. `AGENT_DIARY_USAGE_DIR` environment variable (legacy fallback)
4. Default OS user state directory:
   - Windows: `%LOCALAPPDATA%\t3-tools\usage` (or `$T3_TOOLS_STATE_DIR\usage`)
   - macOS: `~/Library/Application Support/t3-tools/usage` (or `$XDG_STATE_HOME/t3-tools/usage` if set)
   - Linux / POSIX: `${XDG_STATE_HOME:-~/.local/state}/t3-tools/usage`

## Data Source & Cache Freshness Caveats

- **CLI vs. local cache (`--source auto`)**: First attempts `t3 usage limits` (using `T3_CLI` / `--t3-cmd`, `t3` on `PATH`, or standard T3 CLI locations such as `$T3CODE_HOME/bin/t3`, `~/.t3/bin/t3`, and `~/.local/bin/t3`). When the installed T3 Code CLI (e.g. `v0.1.16`) does not yet support `usage limits`, it automatically falls back to reading `T3CODE_HOME/caches/*.json` (default `~/.t3/caches/*.json`: `antigravity.json`, `claudeAgent.json`, `codex.json`, etc.), ignoring non-provider caches (`codex-local-probe.json`, `acp-*.json`).
- **Live refresh**: `show --refresh` and `record --refresh` re-read stale providers (`--refresh all` for every supported one) through `claude -p /usage`, `codex app-server` (`account/rateLimits/read`), and `agy usage --json`. None runs a model. Only percentages, window names, and reset times are kept. Only the default `claudeAgent`, `codex`, and `antigravity` instances are refreshed, since each CLI reports its default account. The Claude reader parses English `/usage` text, so a CLI wording change shows up as `refreshError: no_windows_reported`. `codex` is also found in T3 Code's managed copy (`T3CODE_HOME/tools/codex`).
- **Providers without cached quota**: T3 Code sometimes rewrites a provider's cache file without its `usageLimits` (until its next usage poll), or with an empty window list. The `claudeAgent`, `codex`, and `antigravity` providers are then still listed, with no windows, `stale: true` and `unavailableReason: no_cached_usage` (or `cache_unreadable` when the file can't be parsed even after one retry), so `--refresh` reads them live instead of dropping them. `--refresh stale` also re-reads any supported provider that has no windows.
- **Unattended cache freshness**: Neither `t3 usage limits` nor reading local cache triggers a remote provider poll. In T3 Code v0.1.16, periodic refresh (`ManagedServerProvider.refreshOnInterval`) requires `BackgroundPolicy.shouldRunScopeWork({ type: "provider-status" })` (host not power-constrained + an active client lease) or active agent turns (Antigravity throttled to 5 minutes).
- **Staleness tracking**: Every snapshot records `recordedAt`, `checkedAt`, `ageMinutes`, `stale` (default threshold: 90 minutes, `--stale-minutes`), and `unchangedFromPrevious`. Summary calculations compute `estimatedConsumedPercent` and `resetCount` from distinct `checkedAt` samples only so repeated stale cache reads are never double-counted.

## Diary Summary Compatibility

`summary` defaults match `agent-diary` conventions:
- **Target date**: KST 09:00 cutoff (before 09:00 KST targets yesterday; from 09:00 KST onward targets today), overridable via `--date YYYY-MM-DD`.
- **Window**: `--window diary` (default) aggregates `target 06:00 – next day 06:00 KST`; `--window day` aggregates `00:00 – 24:00 KST`.
- **Hourly table**: Pass `--hourly` to include an hourly breakdown table (`*` marks stale cache snapshots).

## Hourly Scheduling (Optional)

### macOS (`launchd`)

After installing `t3-tools` via `./scripts/install.sh --bin`, you can create a user LaunchAgent (e.g. `~/Library/LaunchAgents/local.t3-tools.usage-record.plist`) invoking `$HOME/.local/bin/t3-tools usage record` with `<key>StartInterval</key><integer>3600</integer>`.

### Linux (`cron` or `systemd --user`)

Example `crontab -e` entry (runs at minute 0 every hour):

```cron
0 * * * * $HOME/.local/bin/t3-tools usage record >/dev/null 2>&1
```

### Windows (Task Scheduler)

Using `t3-tools` (after running `scripts/install.ps1 -InstallBin`):

```powershell
$action = New-ScheduledTaskAction -Execute "$env:USERPROFILE\.local\bin\t3-tools.cmd" -Argument "usage record"
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours((Get-Date).Hour + 1) -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "T3Tools-UsageRecord" -Action $action -Trigger $trigger -Description "Record T3 Code subscription usage limits hourly"
```

Or directly via `mise` without installing `bin/`:

```powershell
$action = New-ScheduledTaskAction -Execute "mise" -Argument "-C <path-to-t3-tools> run t3-tools:usage:record"
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours((Get-Date).Hour + 1) -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "T3Tools-UsageRecord" -Action $action -Trigger $trigger -Description "Record T3 Code subscription usage limits hourly"
```
