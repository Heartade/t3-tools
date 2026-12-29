# `route` — Agent Routing Inputs

Gives agents everything they need to choose a provider, model, and effort before delegating work, in one call:

1. **Quota**: live subscription windows from the sibling [`usage`](../usage/README.md) tool (`usage show --format json`, run as a subprocess), enriched with `elapsedPercent`, `paceSlackPercent`, `minutesUntilReset`, `earlyWindow`, and `nearLimit`.
2. **Models**: each provider's models from T3 Code's provider caches, read through a strict whitelist (model id, name, default flag, aliases, option ids and values).
3. **Plans**: a user-maintained routing profile with the subscription plan per provider. Price, capacity weight, and per-model ratings are optional.
4. **Confirmation policy**: which picks the user must approve before a delegation. By default, flagship models (Carbon, Astra, Fable) always need approval, and high-tier models (Neon, Sol, Opus) need it at high effort or above.
5. **Past outcomes**: a shared log of finished delegations: provider, model, effort, task class, the quota each one spent, the child's own token counts, and a 1–5 rating of the result. It can be synced between machines.

Providers whose plan is unknown are listed under `needsUserInput` together with the exact command to record the answer, so an agent can ask the user once and save it.

- **Zero external dependencies**: Python 3.9+ standard library only.
- **Privacy-first**: never reads, logs, or prints auth payloads, emails, tokens, workspace IDs, or file paths from caches. Refuses symlinked profiles and cache directories.

## Commands

`inputs` and `setup` read quota live through the provider CLIs by default. Providers with separate pools (Antigravity) get one table row per pool, and each model carries the `quotaWindows` it draws from.

```sh
t3-tools route inputs                         # Markdown summary
t3-tools route inputs --no-refresh            # cached quota only (default reads it live)
t3-tools route inputs --format json           # JSON (models: id, name, default, effort levels)
t3-tools route inputs --format json --models full   # every model option
t3-tools route inputs --models none           # plans and quota only

t3-tools route setup                          # interactive: walk through plans (and optional ratings)

t3-tools route plan show [--format json]
t3-tools route plan set claudeAgent --plan "Max 20x" [--price '$200/mo'] [--capacity-weight 4] [--notes ...]
t3-tools route plan set claudeAgent --price -  # '-' clears a field
t3-tools route plan unset claudeAgent

t3-tools route model set codex <model-id> [--tier 1-5] [--cost 1-5] [--windows primary,secondary] [--notes ...]
t3-tools route model unset codex <model-id>

t3-tools route confirm check codex gpt-6.2-sol --effort high   # "ask the user first: …" or "no confirmation needed"
t3-tools route confirm show [--format json]
t3-tools route confirm set --always carbon,astra,fable --high-effort neon,sol,opus --efforts high,xhigh,max,ultra,ultrathink,persistent
t3-tools route confirm set --high-effort none    # 'none' empties a list, '-' restores its default

t3-tools route outcome start codex <model-id> [--effort medium] [--task-class standard] [--task "one line"]   # prints an id
t3-tools route outcome finish <id> --rating 1-5 [--verdict too-expensive|adequate|too-weak] [--notes ...] [token flags]
t3-tools route outcome cancel <id>            # the delegation never ran
t3-tools route outcome add codex <model-id> --rating 4 [--spent secondary=3,primary=10] [token flags] [...]   # no start snapshot
t3-tools route outcome tokens [token flags] [--since <ISO time>] [--format json]   # show counts, record nothing
t3-tools route outcome pending                # started, unfinished delegations on this machine
t3-tools route outcome list [--provider P] [--model M] [--task-class C] [--days N] [--limit 20] [--format json]
t3-tools route outcome stats [same filters] [--format json]
t3-tools route outcome dir [<path> | -]       # show, or save the shared directory in the profile
```

Via `mise`: `mise run t3-tools:route:inputs -- --format json`, `mise run t3-tools:route:plan -- set codex --plan Plus`, `mise run t3-tools:route:outcome -- stats`, `mise run t3-tools:route:test`.

`setup` is the only interactive command. It refuses to run without a terminal (exit `2`) and points to `plan set`. Everything else is non-interactive.

Shared flags (accepted before or after the subcommand): `--profile <path>`, `--t3-home <path>`, `--outcomes-dir <path>`. `inputs`/`setup` also take `--source auto|cli|cache`, `--stale-minutes N`, `--include-disabled`, and `--usage-json <file|->` (use an existing `usage show --format json` output instead of running it).

## Profile

Location, first match wins:

1. `--profile <path>` (relative paths resolve against `T3_TOOLS_CALLER_CWD`)
2. `T3_TOOLS_ROUTE_PROFILE`
3. `<t3-tools state dir>/route/profile.json`: `%LOCALAPPDATA%\t3-tools\route\profile.json` on Windows, `~/Library/Application Support/t3-tools/route/profile.json` on macOS (unless `XDG_STATE_HOME` is set), `${XDG_STATE_HOME:-~/.local/state}/t3-tools/route/profile.json` on Linux (`T3_TOOLS_STATE_DIR` overrides the root)

Every field is optional. Missing or invalid values are reported in `warnings` and treated as undefined.

```json
{
  "schemaVersion": 1,
  "reviewedAt": "2026-12-25",
  "providers": {
    "claudeAgent": {
      "plan": "Max 20x",
      "price": "$200/mo",
      "capacityWeight": 4,
      "notes": "free text",
      "models": {
        "claude-fable-5-2": { "tier": 5, "cost": 5, "quotaWindows": ["five_hour", "seven_day", "seven_day_fable"], "notes": "" }
      }
    },
    "acpRegistry_local_general": { "plan": "local" }
  }
}
```

| Field | Meaning |
| --- | --- |
| `plan` | Plan name as the provider calls it. `none` = no subscription, `local` = runs on your hardware |
| `price` | Free text, e.g. `$20/mo` |
| `capacityWeight` | Positive number: capacity relative to your other plans. Agents estimate it from plan names when unset |
| `models.<id>.tier` / `cost` | Integers 1–5: capability and relative quota burn. Agents use their own knowledge when unset |
| `models.<id>.quotaWindows` | Window ids from `usage show` that this model draws from |
| `confirmation` | The confirmation policy, saved only where it differs from the default (see below) |
| `reviewedAt` | Set on every save. `inputs` warns after 60 days |

### Confirmation policy

Agents must ask the user before delegating to these picks:

| Key | Default | Meaning |
| --- | --- | --- |
| `always` | `carbon`, `astra`, `fable` | Flagship families: confirm at any effort |
| `highEffort` | `neon`, `sol`, `opus` | High-tier families: confirm at an effort in `efforts` |
| `efforts` | `high`, `xhigh`, `max`, `ultra`, `ultrathink`, `persistent` | Effort values that count as high or above |

- **Matching:** a family matches a whole word in the model id or display name, case ignored. `sol` matches `gpt-6.2-sol` but not `console`, and `carbon` matches `Orchestrator (Carbon)`.
- **No effort given:** the model's default effort from T3's catalog counts. If the catalog has no default (Claude models), a high-tier family needs confirmation.
- **In `inputs`:** each model carries `confirm` (`always`, `high-effort` or `null`), `confirmEfforts` (its effort values that trigger it), `confirmAtDefaultEffort` and `defaultEffort`. Markdown marks these ⚠ and ⚠high.
- **`confirm check`** gives the answer for one pick, with `needsConfirmation`, `rule`, `family` and `reason` in JSON. It always exits `0`.

## Outcome log

Agents record one outcome per delegation, so later routing decisions can tell whether a provider/model pair is too expensive, adequate, or too weak for a kind of task.

- **`outcome start`** reads quota live (as `inputs` does) and stores a snapshot of the provider's windows locally under `<state dir>/route/pending/`. **`outcome finish`** reads quota again and records the change in used % for each window the model draws from (the same `quotaWindows` that `inputs` assigns). If either read isn't live, or a window resets mid-task, that spend is recorded as not measured (`spendNote`, `reset: true`). It is never guessed.
- Spend is an **upper bound**: anything else that used the provider meanwhile is included, such as the user, the parent agent, or other children. `concurrent` counts the overlapping delegations on the same provider that this machine knows about. Providers report whole percents (Claude) or finer, so small tasks often show `0`. Medians over several runs are what count.
- **Ratings**: `--rating` is the quality of the result (1 unusable, 2 major rework, 3 usable with fixes, 4 minor touch-ups, 5 used as-is). `--verdict` is the fit for the task: `too-expensive` (a cheaper model or effort would have done), `adequate`, or `too-weak`.
- `inputs` adds an `outcomes` section: one row per provider/model/task class, with runs, average rating, verdict counts, median and max spend per window, median tokens per run, and the efforts used.

### Token counts

Quota spend includes everything else that used the provider meanwhile. Token counts belong to the child alone. Name the child on `finish`, `add`, or `tokens` with any of these flags (all repeatable; sources are summed):

| Flag | Source | Covers |
| --- | --- | --- |
| `--thread <id>` | T3 Code's per-turn counts in `T3CODE_HOME/userdata/statev2.sqlite` | `delegate_task` children on Claude, Codex, Antigravity. On `finish`, only turns started after `outcome start` count, so a reused thread's earlier work is excluded |
| `--thread <id>` (GitHub Copilot child) | Copilot's `~/.copilot/session-store.db`, over the thread's time span | T3 gets no counts from Copilot over ACP. Every Copilot request in that span is counted: `approximate` |
| `--claude-agent <id>` | `~/.claude/projects/*/*/subagents/agent-<id>.jsonl` (or `CLAUDE_CONFIG_DIR`) | Claude Code `Agent` subagents, each API message counted once |
| `--codex-session <id or nickname>` | `~/.codex/sessions/**/rollout-*-<id>.jsonl` (or `CODEX_HOME`), last `token_count` event | Codex sessions, including `spawn_agent` subagents. A nickname matches subagents started since the start time |
| `--copilot-session <id>` | Copilot's store, one session | GitHub Copilot CLI |
| `--copilot-window` (`finish`, `tokens --since`) | Copilot's store, every request since the start | `approximate` |

Local and Experimental ACP providers report no tokens (T3 records only context size and a cost of 0); `durationMinutes` is their measure.

The record's `tokens` field: `status` (`complete`, `partial`, `approximate`, `unavailable`), `inputTokens` (all input, including cache reads and writes), `cachedInputTokens`, `cacheWriteTokens`, `outputTokens` (includes `reasoningTokens`), `calls`, `models[]` (as executed, e.g. `gemini-4-neon-high`), optional `sideInputTokens`/`sideOutputTokens` (Claude's background calls, not in the totals), optional `aiu` and `premiumRequests` (Copilot), and `sources[]` (`source`, `ref`, `status`, `note`). Fresh input is `inputTokens − cachedInputTokens − cacheWriteTokens`. `stats` reports `medianTokens` (`totalTokens`, `freshInputTokens`, `outputTokens`, `runs`, `approximateRuns`, optional `aiu`).

Limits:

- Every source is local. A child that ran on another machine records `thread_not_on_this_machine`.
- T3's database layout is not a public interface. If a T3 update changes it, counts become `unavailable` rather than wrong.
- Native subagents a child starts itself are counted by the child's provider, not always in T3's turn totals (`note` says when a turn used them).
- Tokens are not quota. Providers weight models, caching, and reasoning differently.

Privacy: only counts, model ids, timestamps, and ids used for matching are read. Message text, prompts, paths, account ids, and user ids are never copied, and symlinked files are refused.

### Sharing between machines

Each machine appends only to its own file, `<outcomes dir>/<machine id>.jsonl`, where the machine id is random and kept in `<state dir>/route/machine-id`. Each machine reads every `*.jsonl` in the directory and removes duplicates by record id. Point every machine at the same synced folder (Dropbox, iCloud Drive, OneDrive, Syncthing, or a Git repo where each machine commits its own file) and no two machines ever write the same file:

```sh
t3-tools route outcome dir "~/Library/Mobile Documents/com~apple~CloudDocs/t3-tools/outcomes"   # saved in this machine's profile
```

Location, first match wins: `--outcomes-dir`, `T3_TOOLS_ROUTE_OUTCOMES_DIR`, the profile's `outcomesDir`, then `<state dir>/route/outcomes`. A symlinked directory or file is refused, so give the real path.

Each record keeps only these fields: `id`, `recordedAt`, `machine`, `provider`, `model`, `effort`, `taskClass` (`mechanical|standard|hard|frontier`), `task` (one line, at most 200 characters), `rating`, `verdict`, `notes` (one line, at most 500 characters), `plan` (from the profile when recorded), `startedAt`, `durationMinutes`, `spend[]` (`window`, `label`, `deltaPercent`), `spendMeasured`, `spendNote`, `concurrent`, `tokens` (see [Token counts](#token-counts)). Unknown fields in other machines' files are dropped on read. Never put secrets, names, or file paths in `task` or `notes`.

## Report fields (`inputs --format json`)

- `providers[]`: `id`, `label`, `status`, `subscriptionMetered` (has quota windows), `plan`, `planKnown`, `quota` (`minRemainingPercent`, `minLongWindowPaceSlackPercent`, `nearLimitWindows`, `windows[]`, `stale`, `ageMinutes`, `resetCredits`), `models[]` (with `rating`, or `null`, and the `confirm` fields).
- `confirmation`: `policy` and a one-line `rule` (see [Confirmation policy](#confirmation-policy)).
- `outcomes`: `dir`, `dirSource`, `records`, `groups[]` (see [Outcome log](#outcome-log)).
- `needsUserInput[]`: `kind: plan_unknown`, `priority` (`required` for providers with quota windows), `question`, `recordWith`.
- `warnings[]`: stale quota, quota or catalog unavailable, invalid profile values, old profile review.
- `thresholds`: near-limit floors: session windows `< 10%`, windows of a day or longer `< 15%`.

Pace slack is `elapsedPercent − usedPercent`, where `elapsedPercent = 100 × (1 − minutesUntilReset / windowDurationMins)`. A window with no reset time and 0% used is `notStarted` and counts as `+100`. A window with under 5% elapsed and at most 5% used is an `earlyWindow` and reports `paceSlackPercent: null`, because pace that early is noise (1% used in the first hour of a week would read as over pace). Heavier early use still reports pace, since burning half a week's quota in its first hour is a real signal. Such windows are left out of the pool and provider pace minimums; when they are the only weekly windows, `paceJustStarted: true` is set and the table shows "just started".

The command exits `0` even when quota can't be read (`quotaSource.error` explains why), so plans and models stay usable. It exits `1` on an unreadable or symlinked profile and `2` on invalid arguments.
