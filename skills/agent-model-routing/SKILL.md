---
name: agent-model-routing
description: Choose the provider, model, and reasoning effort before delegating work to another agent — T3 Code `delegate_task`, Claude Code `Agent` subagents, Codex `spawn_agent`, Workflow `agent()` calls, or scheduled agent runs. Reads remaining subscription quota, the user's subscription plan per provider, and available models from `t3-tools route inputs`, and past outcomes (quota spent, token counts, and 1-5 ratings) of earlier delegations, and asks the user when a plan is unknown, the choice is genuinely unclear, or the pick needs their confirmation (flagship models, or high-tier models at high effort or above). Use whenever you are about to start a subagent or child task whose provider or model the user has not fixed, when a delegated task finishes and its result should be rated and recorded, or when asked which model or provider to use.
---

# Agent Model Routing

Pick the **cheapest model that can do the task well**, on the **provider with the most quota to spare**, at the **lowest effort that suffices**. Run this before every delegation where the provider or model is your choice.

## 0. Skip conditions

- The user named a provider, model, or effort: use exactly that. Never switch unasked, even if quota is low; warn instead. A pick the user named in full (model and effort) counts as confirmed. Anything you fill in yourself is still subject to [Ask before expensive picks](#ask-before-expensive-picks).
- The task is a handful of tool calls: do it yourself. A subagent always costs more than it looks.

## 1. Gather inputs

```sh
t3-tools route inputs                  # compact Markdown: plans, live quota, pace, models, open questions
t3-tools route inputs --format json    # same data for programmatic use (add --models full for every option)
# without the launcher: mise run t3-tools:route:inputs -- --format json
```

**Quota is read live by default** through the claude / codex / agy CLIs (a few seconds, no model runs). Don't pass `--no-refresh` for a routing decision. If a provider still shows `stale: true` or a `refreshError` (e.g. its CLI is missing or signed out), treat its numbers as old and say so.

The report gives, per provider:

- **Plan**: `plan` (the subscription the user is on), plus optional `price` and `capacityWeight`.
- **Quota windows**: `remainingPercent`, `resetsAt`, `elapsedPercent`, `paceSlackPercent`, `notStarted`, `earlyWindow`, `nearLimit`, `stale`.
- **Models**: id, default flag, and effort levels. Optional user ratings: `tier` 1–5, `cost` 1–5, `quotaWindows`. `confirm` says whether the user must approve the pick: `always`, or `high-effort` (at any of `confirmEfforts`, and at the default effort when `confirmAtDefaultEffort`). Markdown marks these ⚠ and ⚠high.
- **Past outcomes** (`outcomes.groups`, "Past outcomes" in Markdown): per provider/model/task class, the number of runs, the average 1–5 rating, verdict counts (`too-expensive`, `adequate`, `too-weak`), the median quota spent per window, and the median tokens per run (`medianTokens`: total, fresh input, output) where they were counted. These come from every agent on every machine that shares the outcome log.
- **`needsUserInput`** and **`warnings`**.

In T3 Code, also call `orchestrator_capabilities` (once per thread). It is the authority on which `providerInstanceId`, model ids, and option values `delegate_task` accepts. Read quota once per routing decision, and reuse it for a whole fan-out.

## 2. Resolve unknown plans: ask the user

The plan is the one input you cannot infer. Before routing, check `needsUserInput`:

- **Ask** about every `priority: "required"` entry: a provider with tracked subscription quota whose plan is unknown. Put all unknown plans in **one** question, then record each answer:
  `t3-tools route plan set <provider> --plan "<answer>"` (add `--price` if they mention one).
- Ask about `optional` entries (providers without quota data, e.g. Copilot or local models) only if you are actually considering routing there.
- Answers are recorded for every future session, so ask once, not every time.
- If the user prefers a guided flow, suggest they run `t3-tools route setup` in a terminal. It is interactive, so never run it yourself.

## 3. Classify the task → capability needed and starting effort

| Class | Examples | Capability | Start effort |
| --- | --- | --- | --- |
| Mechanical | rename, format, bulk edits with a clear rule, grep-and-summarize, changelog | light/fast models | low |
| Standard | implement a well-specified change, write tests, focused research, docs | mid-tier | medium |
| Hard | ambiguous specs, subtle debugging, architecture, security or correctness review, large refactors | top-tier | high |
| Frontier | a top-tier attempt failed, very high stakes, or the user asks for the best | the strongest available | high |

**Past outcomes beat guesses.** When `outcomes.groups` has runs for a candidate on this task class (or a neighbouring one):

- Mostly `too-weak`, or an average rating under 3: step up a tier or an effort level.
- Mostly `too-expensive` with ratings of 4 or more: try the next cheaper model or effort.
- Median spend tells you what one run costs. Compare it with `remainingPercent` before a fan-out: 10 children × 4% weekly is 40%.
- Median tokens are the child's own usage, so they are the fairer comparison between models. Fresh input and output drive cost; cached input is cheap. Tokens are not quota: convert with the spend column when both exist.
- One or two runs are an anecdote, not a rule. Spend is an upper bound, because other use of the provider during the run counts too.

**Ratings are optional.** When a model has no `rating`, place it with your own knowledge of the model family. Within a family, newer and larger is stronger (e.g. Claude: Haiku < Sonnet < Opus < Fable). For a model name you cannot place, prefer the provider's `isDefault` model. A user-set `tier`/`cost` overrides your judgment.

Bias rules:

- Prefer a **stronger model at lower effort** over a weaker one at max effort. `max`/`ultra`/`ultrathink`/`persistent` efforts multiply token use: use them only on request or after a failed attempt.
- **Independent review** (code review, verification, second opinion): prefer a different provider or model family than the one that wrote the work.
- **Fan-out** of many similar children: lowest adequate capability, spread across providers with slack.
- **Private or offline-safe mechanical work** can go to `local` models when present. They are free but weaker and slower.

## 4. Weigh quota and plan

Drop candidates whose provider `status` isn't `ready`, has `needsUsageAccess`, or has a `nearLimit` window the model draws from. Each model lists those windows in `quotaWindows`.

**Separate pools are separate budgets.** Antigravity meters "Gemini Models" and "Claude and GPT models" apart: the table has one row per pool, models are listed under their pool (`quotaPool`), and `quota.pools` has each pool's numbers. Judge a model only by its own pool, and never skip the provider because the other pool is low. A model-scoped window such as Claude's "Weekly · Fable" applies only to the models that list it.

Among the rest:

1. **Pace slack** (`paceSlackPercent`, already computed): positive means under-used for this point in the window. Use the minimum across the candidate's weekly windows. A `notStarted` window counts as fully available. An `earlyWindow` (under 5% of the window elapsed and at most 5% used; "just started" in the table) has no pace figure because it would be noise: treat it as available unless its `remainingPercent` is low.
2. **Plan capacity**: the same % is worth more on a bigger plan. Estimate relative capacity from the plan names with your own knowledge; a user-set `capacityWeight` overrides your estimate. Plan `none` means no subscription: treat its capacity as small and avoid paying per use unless asked. Plan `local` means free, but limited by the user's hardware.
3. **Use-it-or-lose-it**: a weekly window resetting within ~24 h with a lot remaining is the best place for heavy work.
4. **Stale data** (`stale: true`): the live read failed, so the numbers are optimistic. Prefer fresh providers when it is close.

## 5. Choose, or ask when confidence is very low

Pick the lowest adequate capability, then the best quota position. Break ties by lower cost, then by the parent's own provider (cheaper hand-off).

**Ask the user instead of guessing** when any of these hold:

- Every adequate candidate is near limit, unavailable, or has stale or missing quota data.
- The choice spends a lot: a large fan-out, long runs at high effort, or a pick that would push a weekly window below its floor.
- The task needs capability you cannot confidently place on any available model, or the signals conflict sharply (e.g. the only strong model is on the provider with no quota).

Don't ask about routine choices where the cheap answer is clearly fine. When you do ask, make the question self-contained: 2–3 concrete options (provider / model / effort, each with a one-line trade-off) and your recommendation first. Use your structured question tool if you have one (e.g. Claude Code's `AskUserQuestion`), otherwise ask in chat and wait.

**If you cannot ask** (you are a child agent, a scheduled run, or non-interactive): choose conservatively — the cheapest adequate model on the parent's provider — and list the unknown plans or low-confidence choice in your final report.

### Ask before expensive picks

This is the user's standing rule. It overrides "don't ask about routine choices":

- **Flagship models** (Carbon, Astra, Fable families) need the user's confirmation at any effort.
- **High-tier models** (Neon, Sol, Opus families) need it at **high effort or above**: `high`, `xhigh`, `max`, `ultra`, `ultrathink`, `persistent`.
- **When no effort is passed**, the model's default effort counts. If the default is unknown, ask, or pass an effort below high.
- **Inherited models count.** A Claude `Agent`, a Codex `spawn_agent`, or a Workflow `agent()` with no model runs on the parent's model and effort. From an Opus parent at high effort, pass a cheaper model or a lower effort explicitly, or ask.

Check the exact pick before dispatching. The user may have changed the policy (`t3-tools route confirm show`):

```sh
t3-tools route confirm check <provider> <model> --effort <value>   # "ask the user first: …" or "no confirmation needed"
```

When it says to ask:
1. Ask before dispatching. Name the provider, model and effort, why it needs that tier, what one run is likely to cost (past outcomes or quota), and the best cheaper alternative.
2. Wait for a yes. A yes covers the delegations you described (one child, or the batch you named), not later ones.
3. If you cannot ask (child agent, scheduled run, or non-interactive), don't use the pick. Choose the best option that needs no confirmation, and say in your final report that a stronger pick was skipped.

Before dispatching, state the choice in one line:
`Routing: codex / <model> (reasoningEffort=medium): standard task; Claude weekly is near pace, Codex has +20 slack on a larger plan.`

## 6. Dispatch with the right tool

Use the live schema of your tool. These are shapes, not exact signatures:

| Environment | Same provider as you, default settings | Other provider, model, or settings |
| --- | --- | --- |
| T3 Code (any agent) | Native subagent tool (Claude `Agent`, Codex `spawn_agent`) | `delegate_task` with `target: { providerInstanceId, model, options: { <effort option id>: <value> } }`. Effort option ids vary (`effort`, `reasoningEffort`, `thought_level`): copy them from `orchestrator_capabilities` or the `effort` field of `route inputs` |
| Claude Code (no T3) | `Agent` with `model` alias (`haiku`/`sonnet`/`opus`/`fable`) | Not available: route within Claude only |
| Codex (no T3) | `spawn_agent` per its schema | Not available |
| Workflow scripts | `agent(prompt, { model })` per the workflow reference | |

## 7. Record the outcome

Record every delegation you routed, so the next agent knows how it went. This is cheap: two commands and a few seconds of quota reads.

```sh
id=$(t3-tools route outcome start <provider> <model> --effort <value> --task-class standard --task "Add retry to the HTTP client")
# … delegate, wait, and review the child's result …
t3-tools route outcome finish "$id" --rating 4 --verdict adequate --notes "missed one edge case" --thread <childThreadId>
```

Name the child on `finish` so its own token counts are recorded too (all repeatable):

| Child | Flag | Notes |
| --- | --- | --- |
| `delegate_task` on Claude, Codex, or Antigravity | `--thread <childThreadId>` | T3's per-turn counts. Only turns started after `outcome start` count |
| `delegate_task` on GitHub Copilot | `--thread <childThreadId>` | Falls back to Copilot's own log over the thread's time span: `approximate`, with AI units (`aiu`) and premium requests |
| Claude Code `Agent` | `--claude-agent <agentId>` | The id the Agent result reports |
| Codex `spawn_agent` | `--codex-session <id or nickname>` | A nickname matches subagents started since `outcome start` |
| Local or Experimental (ACP) providers | none | They report no tokens and cost no quota; `durationMinutes` is the measure |

- Counts are read on **this machine only**. A child that ran on another machine (`delegate_task` with an `environmentId`) records `thread_not_on_this_machine`; quota spend still works.
- Check before recording with `t3-tools route outcome tokens --thread <id>` (records nothing).
- `tokens.status` is `complete`, `partial` (some turns lacked counts, or one was still running: finish after the child is done), `approximate` (Copilot by time span), or `unavailable`.

- Start just before dispatching. Finish after you have **checked the result**, not when the child says it is done. For a fan-out, record one outcome per child, or one for the batch if all children share a provider and model.
- **Rating** is the quality of the result: 1 unusable or failed, 2 needed major rework, 3 usable with fixes, 4 minor touch-ups, 5 used as-is.
- **Verdict** is the fit for the task: `too-expensive` if a cheaper model or effort would clearly have done, `too-weak` if it missed things a stronger model would have caught or had to be redone, otherwise `adequate`.
- If the child never ran (dispatch failed, or the user cancelled), use `t3-tools route outcome cancel <id>`. If it ran and failed, finish it with rating 1.
- If you forgot to start, use `t3-tools route outcome add <provider> <model> --rating N …` with the same token flags. Spend is then not measured, unless the child reported it (`--spent window=percent`); token counts still are, over the child's whole thread.
- Write `--task` and `--notes` as one generic line: what kind of work it was. Never include secrets, names, emails, file paths, or customer data. The log may be synced between machines.
- Child agents and scheduled runs can record too. Pass the outcome id to whoever reviews the result.

## 8. Worked example (illustrative numbers)

Plans recorded: Claude on a top-tier plan, Codex on an entry plan, Antigravity unknown → ask once, then record it.

Quota: Claude weekly pace slack +3. Codex weekly −4 with 22% left. Antigravity Gemini weekly +38, and its Claude/GPT pool not started.

- *Mechanical bulk edit*: a light Gemini model on Antigravity (largest slack). Claude Haiku is the alternative.
- *Hard review of Claude-written code*: top-tier from a different family. Codex is over pace on a small plan, so use Antigravity's strongest Gemini model, or a Claude model via Antigravity's unused third-party pool.
- *Standard implementation in this Claude thread*: Claude is near pace on a big plan. Native `Agent` with Sonnet at medium.
- *Twenty-child fan-out at high effort*: big spend, so confirm the provider split with the user first.
- *Past outcomes show `codex / <model>` on standard tasks: 6 runs, average 4.5, verdicts mostly `too-expensive`*: try the next cheaper Codex model, or a lower effort, for this standard task.

## Rules

- Never read raw `T3CODE_HOME/caches/*.json` (`~/.t3/caches/*.json`) or the profile file directly. Use `t3-tools route` and `t3-tools usage` (see the `t3-usage` skill).
- The profile holds plan names, prices, and ratings only: never record account ids, emails, or tokens in it.
- Never read or edit outcome files directly, and never read T3's database, Claude or Codex transcripts, or Copilot's store yourself for token counts: use `t3-tools route outcome tokens|list|stats` and `inputs`. To share outcomes between machines, the user points each machine at a synced folder with `t3-tools route outcome dir <path>`.
- If `warnings` says the profile review is old, ask the user once whether their plans are still current.
- Never dispatch a pick that `route confirm check` flags without the user's yes in this conversation. Only the user changes the policy (`t3-tools route confirm set`).
