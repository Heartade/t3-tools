"""Token counts for a finished delegation, read from where each provider records them.

Quota deltas (``outcome start`` / ``finish``) include everything else that used the
provider meanwhile. Token counts belong to the child alone, so they are the better
measure of what a task cost. Sources, all local to this machine:

* ``t3-thread``: T3 Code's per-turn counts (``statev2.sqlite``, table
  ``orchestration_v2_projection_provider_turns``, ``payload_json.turnTokenUsage``).
  Covers every ``delegate_task`` child whose provider reports usage (Claude, Codex,
  Antigravity). ACP providers report nothing; GitHub Copilot children fall back to
  Copilot's own store over the thread's time span.
* ``claude-agent``: Claude Code subagent transcripts
  (``~/.claude/projects/*/*/subagents/agent-<id>.jsonl``, ``message.usage``).
* ``codex-session``: Codex rollout files (``~/.codex/sessions/**/rollout-*-<id>.jsonl``,
  last ``token_count`` event), which include native ``spawn_agent`` subagents.
* ``copilot``: GitHub Copilot CLI's ``~/.copilot/session-store.db``,
  table ``assistant_usage_events`` (tokens plus AI units).

Every source is read through a whitelist: counts, model ids, timestamps and ids used
for matching. Message text, prompts, paths, accounts and user ids are never read into
the result. Symlinked files are refused.

Convention (T3's): ``inputTokens`` is all input, *including* cache reads
(``cachedInputTokens``) and cache writes (``cacheWriteTokens``); ``reasoningTokens`` is
part of ``outputTokens``.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

from t3_route.outcomes import is_symlinked, parse_time

COUNT_FIELDS = ("inputTokens", "cachedInputTokens", "cacheWriteTokens", "outputTokens", "reasoningTokens")
SIDE_FIELDS = ("sideInputTokens", "sideOutputTokens")
STATUSES = ("complete", "partial", "approximate", "unavailable")
SOURCES = ("t3-thread", "claude-agent", "codex-session", "copilot")
# Turns that began this long before `outcome start` still count (clock skew, fast children).
START_TOLERANCE = timedelta(seconds=5)
REF_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._:%-]{1,255}$")
MAX_MODELS = 8


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def _ref(value: str, what: str) -> str:
    if not isinstance(value, str) or not REF_PATTERN.match(value):
        raise ValueError(f"not a valid {what}: {value!r}")
    return value


def _model(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= 80 and re.match(r"^[0-9A-Za-z][0-9A-Za-z._:/@+-]*$", text) else None


def new_usage(source: str, ref: str) -> Dict[str, Any]:
    usage: Dict[str, Any] = {"source": source, "ref": ref, "status": "unavailable", "note": None, "calls": 0,
                             "models": []}
    for field in COUNT_FIELDS:
        usage[field] = 0
    return usage


def _add_model(usage: Dict[str, Any], model: Any) -> None:
    name = _model(model)
    if name and name not in usage["models"] and len(usage["models"]) < MAX_MODELS:
        usage["models"].append(name)


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.execute("pragma query_only = 1")
    return conn


# ---------------------------------------------------------------------------
# T3 Code threads
# ---------------------------------------------------------------------------


def t3_state_db(t3_home: Path) -> Optional[Path]:
    for candidate in (t3_home / "userdata" / "statev2.sqlite", t3_home / "statev2.sqlite"):
        if candidate.is_file():
            return candidate
    return None


def t3_thread_usage(t3_home: Path, thread_id: str, since: Optional[datetime] = None) -> Dict[str, Any]:
    """Sum T3's per-turn counts for one thread (turns started at or after ``since``)."""
    _ref(thread_id, "T3 thread id")
    usage = new_usage("t3-thread", thread_id)
    db = t3_state_db(t3_home)
    if db is None:
        usage["note"] = "t3_state_not_found"
        return usage
    if is_symlinked(db):
        usage["note"] = "t3_state_symlinked"
        return usage
    try:
        conn = _open_ro(db)
        try:
            rows = conn.execute(
                "select t.started_at, t.completed_at, t.payload_json, a.provider_instance_id "
                "from orchestration_v2_projection_provider_turns t "
                "left join orchestration_v2_projection_run_attempts a on a.attempt_id = t.run_attempt_id "
                "where t.thread_id = ? order by t.started_at",
                (thread_id,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        usage["note"] = f"t3_state_unreadable: {str(exc)[:80]}"
        return usage

    cutoff = since - START_TOLERANCE if since is not None else None
    selected = []
    for started_at, completed_at, payload_json, instance in rows:
        started = parse_time(started_at)
        if cutoff is not None and started is not None and started < cutoff:
            continue
        selected.append((started_at, completed_at, payload_json, instance))
    if not selected:
        usage["note"] = "no_turns_since_start" if rows else "thread_not_on_this_machine"
        return usage

    instances = sorted({i for *_, i in selected if isinstance(i, str) and i})
    usage["providerInstance"] = instances[0] if len(instances) == 1 else None
    usage["span"] = {"from": selected[0][0], "to": max((c or s) for s, c, *_ in selected)}
    counted = missing = running = 0
    side_in = side_out = 0
    subagents = False
    for _started, completed_at, payload_json, _instance in selected:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except (TypeError, json.JSONDecodeError):
            payload = {}
        turn = payload.get("turnTokenUsage") if isinstance(payload, dict) else None
        if not completed_at:
            running += 1
        if not isinstance(turn, dict) or turn.get("usageStatus") not in ("complete", "partial"):
            missing += 1
            continue
        counted += 1
        if turn.get("usageStatus") == "partial":
            missing += 1
        usage["inputTokens"] += _int(turn.get("inputTokens"))
        usage["cachedInputTokens"] += _int(turn.get("cachedInputTokens"))
        usage["cacheWriteTokens"] += _int(turn.get("cacheCreationTokens"))
        usage["outputTokens"] += _int(turn.get("outputTokens"))
        usage["reasoningTokens"] += _int(turn.get("reasoningTokens"))
        other = turn.get("otherUsage") if isinstance(turn.get("otherUsage"), dict) else {}
        side_in += _int(other.get("inputTokens"))
        side_out += _int(other.get("outputTokens"))
        subagents = subagents or turn.get("hasSubagents") is True
        for model in turn.get("models") or []:
            _add_model(usage, model)
        if not turn.get("models"):
            _add_model(usage, payload.get("model"))
    usage["calls"] = counted
    usage["turns"] = len(selected)
    if side_in or side_out:
        usage["sideInputTokens"], usage["sideOutputTokens"] = side_in, side_out
    notes = []
    if counted == 0:
        usage["status"] = "unavailable"
        notes.append("provider_reports_no_tokens")
    elif missing or running:
        usage["status"] = "partial"
        notes.append(f"{missing} of {len(selected)} turns without full counts" if missing else "")
        if running:
            notes.append(f"{running} turn(s) still running")
    else:
        usage["status"] = "complete"
    if subagents:
        notes.append("used native subagents (counted by the provider, may be excluded)")
    usage["note"] = "; ".join(n for n in notes if n) or None
    return usage


# ---------------------------------------------------------------------------
# Claude Code subagents
# ---------------------------------------------------------------------------


def claude_home(explicit: Optional[str] = None) -> Path:
    raw = explicit or os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def claude_agent_usage(home: Path, agent_id: str) -> Dict[str, Any]:
    """Sum ``message.usage`` over one subagent transcript, once per API message."""
    _ref(agent_id, "Claude agent id")
    agent_id = agent_id[len("agent-"):] if agent_id.startswith("agent-") else agent_id
    usage = new_usage("claude-agent", agent_id)
    projects = home / "projects"
    matches = sorted(projects.glob(f"*/*/subagents/agent-{agent_id}.jsonl")) if projects.is_dir() else []
    if not matches:
        usage["note"] = "transcript_not_found"
        return usage
    path = matches[0]
    if is_symlinked(path):
        usage["note"] = "transcript_symlinked"
        return usage
    messages: Dict[str, Tuple[Optional[str], Dict[str, Any]]] = {}
    unnamed = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"usage"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                continue
            key = message.get("id") if isinstance(message.get("id"), str) else f"#{unnamed}"
            unnamed += 0 if isinstance(message.get("id"), str) else 1
            # Streamed messages repeat; the last copy carries the final counts.
            messages[key] = (message.get("model"), message["usage"])
    for model, raw in messages.values():
        fresh = _int(raw.get("input_tokens"))
        cached = _int(raw.get("cache_read_input_tokens"))
        written = _int(raw.get("cache_creation_input_tokens"))
        usage["inputTokens"] += fresh + cached + written
        usage["cachedInputTokens"] += cached
        usage["cacheWriteTokens"] += written
        usage["outputTokens"] += _int(raw.get("output_tokens"))
        details = raw.get("output_tokens_details") if isinstance(raw.get("output_tokens_details"), dict) else {}
        usage["reasoningTokens"] += _int(details.get("thinking_tokens"))
        _add_model(usage, model)
    usage["calls"] = len(messages)
    usage["status"] = "complete" if messages else "unavailable"
    usage["note"] = None if messages else "no_usage_in_transcript"
    return usage


# ---------------------------------------------------------------------------
# Codex sessions (including native spawn_agent subagents)
# ---------------------------------------------------------------------------


def codex_home(explicit: Optional[str] = None) -> Path:
    raw = explicit or os.environ.get("CODEX_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _codex_meta(path: Path) -> Optional[Dict[str, Any]]:
    """Whitelisted fields from a rollout's first line (which also holds account fields: dropped)."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = json.loads(handle.readline())
    except (OSError, json.JSONDecodeError):
        return None
    payload = first.get("payload") if isinstance(first, dict) else None
    if not isinstance(payload, dict):
        return None
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    spawn = (source.get("subagent") or {}).get("thread_spawn") if isinstance(source.get("subagent"), dict) else None
    return {
        "id": payload.get("id") if isinstance(payload.get("id"), str) else None,
        "startedAt": payload.get("timestamp") if isinstance(payload.get("timestamp"), str) else None,
        "subagent": payload.get("thread_source") == "subagent",
        "parent": spawn.get("parent_thread_id") if isinstance(spawn, dict) else None,
        "nickname": payload.get("agent_nickname") if isinstance(payload.get("agent_nickname"), str) else None,
    }


def _codex_rollouts(home: Path, since: Optional[datetime]) -> List[Path]:
    root = home / "sessions"
    if not root.is_dir():
        return []
    files = []
    cutoff = (since - timedelta(days=1)).timestamp() if since is not None else None
    for path in root.glob("*/*/*/rollout-*.jsonl"):
        try:
            if cutoff is not None and path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        files.append(path)
    return sorted(files)


def find_codex_session(home: Path, ref: str, since: Optional[datetime] = None) -> Tuple[Optional[Path], Optional[str]]:
    """A rollout by session id, or by subagent nickname among sessions started since ``since``."""
    _ref(ref, "Codex session id or agent nickname")
    root = home / "sessions"
    by_id = sorted(root.glob(f"*/*/*/rollout-*-{ref}.jsonl")) if root.is_dir() else []
    if by_id:
        return by_id[-1], None
    named = []
    for path in _codex_rollouts(home, since):
        meta = _codex_meta(path)
        if not meta or not meta["subagent"] or (meta["nickname"] or "").lower() != ref.lower():
            continue
        started = parse_time(meta["startedAt"])
        if since is not None and (started is None or started < since - START_TOLERANCE):
            continue
        named.append((meta["startedAt"] or "", path))
    if not named:
        return None, "session_not_found"
    named.sort()
    return named[-1][1], ("nickname_matched_several_used_latest" if len(named) > 1 else None)


def codex_session_usage(home: Path, ref: str, since: Optional[datetime] = None) -> Dict[str, Any]:
    usage = new_usage("codex-session", ref)
    path, note = find_codex_session(home, ref, since)
    if path is None:
        usage["note"] = note
        return usage
    if is_symlinked(path):
        usage["note"] = "rollout_symlinked"
        return usage
    meta = _codex_meta(path) or {}
    usage["ref"] = meta.get("id") or ref
    if meta.get("nickname"):
        usage["nickname"] = meta["nickname"]
    total: Optional[Dict[str, Any]] = None
    events = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"token_count"' in line or '"turn_context"' in line:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = entry.get("payload") if isinstance(entry, dict) else None
                if not isinstance(payload, dict):
                    continue
                if entry.get("type") == "turn_context":
                    _add_model(usage, payload.get("model"))
                elif payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                    candidate = payload["info"].get("total_token_usage")
                    if isinstance(candidate, dict):
                        total, events = candidate, events + 1
    if total is None:
        usage["note"] = "no_token_counts_in_rollout"
        return usage
    usage["inputTokens"] = _int(total.get("input_tokens"))
    usage["cachedInputTokens"] = _int(total.get("cached_input_tokens"))
    usage["cacheWriteTokens"] = _int(total.get("cache_write_input_tokens"))
    usage["outputTokens"] = _int(total.get("output_tokens"))
    usage["reasoningTokens"] = _int(total.get("reasoning_output_tokens"))
    usage["calls"] = events
    usage["status"] = "complete"
    usage["note"] = note
    return usage


# ---------------------------------------------------------------------------
# GitHub Copilot CLI
# ---------------------------------------------------------------------------


def copilot_home(explicit: Optional[str] = None) -> Path:
    raw = explicit or os.environ.get("COPILOT_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".copilot"


def copilot_usage(
    home: Path,
    *,
    session_id: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Copilot's own per-request counts, for one session or for a time span (approximate)."""
    ref = _ref(session_id, "Copilot session id") if session_id else "window"
    usage = new_usage("copilot", ref)
    db = home / "session-store.db"
    if not db.is_file():
        usage["note"] = "copilot_store_not_found"
        return usage
    if is_symlinked(db):
        usage["note"] = "copilot_store_symlinked"
        return usage
    query = ("select session_id, model, initiator, input_tokens, output_tokens, cache_read_tokens, "
             "cache_write_tokens, reasoning_tokens, total_nano_aiu, request_multiplier, created_at "
             "from assistant_usage_events")
    params: Tuple[Any, ...] = ()
    if session_id:
        query += " where session_id = ?"
        params = (session_id,)
    try:
        conn = _open_ro(db)
        try:
            rows = conn.execute(query, params).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        usage["note"] = f"copilot_store_unreadable: {str(exc)[:80]}"
        return usage
    low = since - START_TOLERANCE if since is not None else None
    sessions = set()
    nano_aiu = 0
    premium = 0.0
    for sid, model, initiator, inp, out, cread, cwrite, reasoning, aiu, multiplier, created in rows:
        at = parse_time(created)
        if low is not None and (at is None or at < low):
            continue
        if until is not None and (at is None or at > until + START_TOLERANCE):
            continue
        sessions.add(sid)
        usage["calls"] += 1
        usage["inputTokens"] += _int(inp)
        usage["outputTokens"] += _int(out)
        usage["cachedInputTokens"] += _int(cread)
        usage["cacheWriteTokens"] += _int(cwrite)
        usage["reasoningTokens"] += _int(reasoning)
        nano_aiu += _int(aiu)
        if initiator == "user" and isinstance(multiplier, (int, float)) and not isinstance(multiplier, bool):
            premium += max(0.0, float(multiplier))
        _add_model(usage, model)
    if not usage["calls"]:
        usage["note"] = "no_requests_found"
        return usage
    usage["aiu"] = round(nano_aiu / 1e9, 4)
    usage["premiumRequests"] = round(premium, 2)
    usage["sessions"] = len(sessions)
    if session_id:
        usage["status"] = "complete"
    else:
        usage["status"] = "approximate"
        usage["note"] = f"every Copilot request in the time span ({len(sessions)} session(s))"
    return usage


# ---------------------------------------------------------------------------
# Combining sources into one record field
# ---------------------------------------------------------------------------


def combine(usages: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Sum the usable sources into the record's ``tokens`` field (None if none was asked for)."""
    usages = list(usages)
    if not usages:
        return None
    usable = [u for u in usages if u["status"] != "unavailable"]
    statuses = {u["status"] for u in usages}
    if not usable:
        status = "unavailable"
    elif "approximate" in statuses:
        status = "approximate"
    elif statuses != {"complete"}:
        status = "partial"
    else:
        status = "complete"
    out: Dict[str, Any] = {"status": status}
    for field in COUNT_FIELDS:
        out[field] = sum(u[field] for u in usable) if usable else None
    out["calls"] = sum(u["calls"] for u in usable)
    models: List[str] = []
    for u in usable:
        for model in u["models"]:
            if model not in models and len(models) < MAX_MODELS:
                models.append(model)
    out["models"] = models
    for field in SIDE_FIELDS:
        if any(field in u for u in usable):
            out[field] = sum(_int(u.get(field)) for u in usable)
    if any("aiu" in u for u in usable):
        out["aiu"] = round(sum(float(u.get("aiu") or 0) for u in usable), 4)
        out["premiumRequests"] = round(sum(float(u.get("premiumRequests") or 0) for u in usable), 2)
    out["sources"] = [
        {"source": u["source"], "ref": u["ref"], "status": u["status"], "note": u["note"]} for u in usages
    ]
    return out


def normalize_tokens(raw: Any) -> Optional[Dict[str, Any]]:
    """Whitelist a record's ``tokens`` field read from any machine's file."""
    if not isinstance(raw, dict) or raw.get("status") not in STATUSES:
        return None
    out: Dict[str, Any] = {"status": raw["status"]}
    for field in COUNT_FIELDS:
        value = raw.get(field)
        out[field] = _int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    out["calls"] = _int(raw.get("calls"))
    out["models"] = [m for m in (_model(x) for x in (raw.get("models") or [])[:MAX_MODELS]) if m]
    for field in SIDE_FIELDS:
        if field in raw:
            out[field] = _int(raw.get(field))
    for field in ("aiu", "premiumRequests"):
        value = raw.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            out[field] = float(value)
    sources = []
    for item in raw.get("sources") or []:
        if not isinstance(item, dict) or item.get("source") not in SOURCES or item.get("status") not in STATUSES:
            continue
        ref = item.get("ref") if isinstance(item.get("ref"), str) and REF_PATTERN.match(item["ref"]) else None
        note = item.get("note") if isinstance(item.get("note"), str) else None
        sources.append({"source": item["source"], "ref": ref, "status": item["status"],
                        "note": " ".join(note.split())[:160] if note else None})
    out["sources"] = sources
    return out


def fresh_input(tokens: Dict[str, Any]) -> Optional[int]:
    if tokens.get("inputTokens") is None:
        return None
    return max(0, tokens["inputTokens"] - (tokens.get("cachedInputTokens") or 0) - (tokens.get("cacheWriteTokens") or 0))


def total_tokens(tokens: Dict[str, Any]) -> Optional[int]:
    if tokens.get("inputTokens") is None or tokens.get("outputTokens") is None:
        return None
    return tokens["inputTokens"] + tokens["outputTokens"]


def human(value: Optional[float]) -> str:
    if value is None:
        return "—"
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(value) >= limit:
            return f"{value / limit:.3g}{suffix}"
    return f"{value:g}"


def format_tokens(tokens: Optional[Dict[str, Any]]) -> str:
    """One line: '1.2M in (1.1M cached), 35.2k fresh, 6.1k out [complete]'."""
    if not tokens:
        return "no token counts"
    if tokens.get("status") == "unavailable" or tokens.get("inputTokens") is None:
        reasons = "; ".join(s["note"] for s in tokens.get("sources") or [] if s.get("note")) or "no data"
        return f"tokens unavailable ({reasons})"
    parts = [f"{human(tokens['inputTokens'])} in ({human(tokens.get('cachedInputTokens'))} cached)",
             f"{human(fresh_input(tokens))} fresh", f"{human(tokens['outputTokens'])} out"]
    if tokens.get("aiu") is not None:
        parts.append(f"{tokens['aiu']:g} AIU")
    return ", ".join(parts) + f" [{tokens['status']}]"
