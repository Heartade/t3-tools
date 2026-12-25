# `route` — Agent Routing Inputs

Gives agents everything they need to choose a provider, model, and effort before delegating work, in one call:

1. **Quota**: live subscription windows from the sibling [`usage`](../usage/README.md) tool (`usage show --format json`, run as a subprocess), enriched with `elapsedPercent`, `paceSlackPercent`, `minutesUntilReset`, `earlyWindow`, and `nearLimit`.
2. **Models**: each provider's models from T3 Code's provider caches, read through a strict whitelist (model id, name, default flag, aliases, option ids and values).
3. **Plans**: a user-maintained routing profile with the subscription plan per provider. Price, capacity weight, and per-model ratings are optional.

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
```

Via `mise`: `mise run t3-tools:route:inputs -- --format json`, `mise run t3-tools:route:plan -- set codex --plan Plus`, `mise run t3-tools:route:test`.

`setup` is the only interactive command. It refuses to run without a terminal (exit `2`) and points to `plan set`. Everything else is non-interactive.

Shared flags (accepted before or after the subcommand): `--profile <path>`, `--t3-home <path>`. `inputs`/`setup` also take `--source auto|cli|cache`, `--stale-minutes N`, `--include-disabled`, and `--usage-json <file|->` (use an existing `usage show --format json` output instead of running it).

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
| `reviewedAt` | Set on every save. `inputs` warns after 60 days |

## Report fields (`inputs --format json`)

- `providers[]`: `id`, `label`, `status`, `subscriptionMetered` (has quota windows), `plan`, `planKnown`, `quota` (`minRemainingPercent`, `minLongWindowPaceSlackPercent`, `nearLimitWindows`, `windows[]`, `stale`, `ageMinutes`, `resetCredits`), `models[]` (with `rating`, or `null`).
- `needsUserInput[]`: `kind: plan_unknown`, `priority` (`required` for providers with quota windows), `question`, `recordWith`.
- `warnings[]`: stale quota, quota or catalog unavailable, invalid profile values, old profile review.
- `thresholds`: near-limit floors: session windows `< 10%`, windows of a day or longer `< 15%`.

Pace slack is `elapsedPercent − usedPercent`, where `elapsedPercent = 100 × (1 − minutesUntilReset / windowDurationMins)`. A window with no reset time and 0% used is `notStarted` and counts as `+100`. A window with under 5% elapsed and at most 5% used is an `earlyWindow` and reports `paceSlackPercent: null`, because pace that early is noise (1% used in the first hour of a week would read as over pace). Heavier early use still reports pace, since burning half a week's quota in its first hour is a real signal. Such windows are left out of the pool and provider pace minimums; when they are the only weekly windows, `paceJustStarted: true` is set and the table shows "just started".

The command exits `0` even when quota can't be read (`quotaSource.error` explains why), so plans and models stay usable. It exits `1` on an unreadable or symlinked profile and `2` on invalid arguments.
