"""Shared log of delegation outcomes: quota spent and a 1-5 rating per provider/model.

Agents record one line per finished delegation. Each machine appends only to its own
file (``<outcomes dir>/<machine id>.jsonl``) and reads every ``*.jsonl`` file in the
directory, so the directory can live in any file-sync folder (or a Git repo) without
two machines ever writing the same file.

Spend is measured as the change in each quota window's used % between ``outcome
start`` and ``outcome finish``. Anything else that used the same provider meanwhile
(the user, the parent agent, other children) is included, so treat it as an upper
bound; ``concurrent`` counts the overlapping delegations this machine knows about.
Token counts (``tokens``, see ``t3_route.tokens``) belong to the child alone and are
the better measure when they are available.

Records hold whitelisted fields only. Free text (``task``, ``notes``) is collapsed to
one line and truncated.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import statistics
import sys
import tempfile
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

OUTCOME_SCHEMA_VERSION = 1
TASK_CLASSES = ("mechanical", "standard", "hard", "frontier")
VERDICTS = ("too-expensive", "adequate", "too-weak")
TASK_MAX_CHARS = 200
NOTES_MAX_CHARS = 500
ID_PATTERN = re.compile(r"^[0-9a-f]{8,32}$")
# A window whose reset time moved later by more than this has rolled over mid-task.
RESET_TOLERANCE_SECONDS = 120


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def clean_text(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def clean_token(value: Any, limit: int = 120) -> Optional[str]:
    """Identifiers (provider, model, effort, window): one line, bounded."""
    return clean_text(value, limit)


def parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


_DARWIN_SYSTEM_SYMLINKS = ("/tmp", "/var", "/etc")


def is_symlinked(path: Path) -> bool:
    """Return True if the file or its nearest existing parent directory is a symlink.

    On macOS, top-level OS symlinks (``/tmp``, ``/var``, ``/etc`` -> ``/private/...``)
    are allowed as parent directories so paths like ``/tmp/profile.json`` work.
    """
    if path.is_symlink():
        return True
    cur = path.parent
    while cur != cur.parent and not cur.exists() and not cur.is_symlink():
        cur = cur.parent
    if not cur.is_symlink():
        return False
    if sys.platform == "darwin" and os.fspath(cur) in _DARWIN_SYSTEM_SYMLINKS:
        return False
    return True


# ---------------------------------------------------------------------------
# Machine id and pending (started, unfinished) delegations: local state only
# ---------------------------------------------------------------------------


def machine_id(route_state: Path) -> str:
    """A random id naming this machine's outcome file. Never derived from host or user names."""
    path = route_state / "machine-id"
    if is_symlinked(path):
        raise ValueError(f"Refusing to read symlinked machine id: {path}")
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if ID_PATTERN.match(text):
            return text
    path.parent.mkdir(parents=True, exist_ok=True)
    value = new_id()
    write_atomic(path, value + "\n")
    return value


def write_atomic(path: Path, text: str) -> None:
    if is_symlinked(path):
        raise ValueError(f"Refusing to write through a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def pending_path(pending_dir: Path, outcome_id: str) -> Path:
    if not ID_PATTERN.match(outcome_id):
        raise ValueError(f"not an outcome id: {outcome_id!r}")
    return pending_dir / f"{outcome_id}.json"


def save_pending(pending_dir: Path, entry: Dict[str, Any]) -> Path:
    path = pending_path(pending_dir, entry["id"])
    write_atomic(path, json.dumps(entry, ensure_ascii=False, indent=2) + "\n")
    return path


def load_pending(pending_dir: Path, outcome_id: str) -> Optional[Dict[str, Any]]:
    path = pending_path(pending_dir, outcome_id)
    if is_symlinked(path):
        raise ValueError(f"Refusing to read symlinked pending outcome: {path}")
    if not path.is_file():
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"pending outcome {outcome_id} is not valid JSON: {exc}") from exc
    return entry if isinstance(entry, dict) else None


def list_pending(pending_dir: Path) -> List[Dict[str, Any]]:
    if not pending_dir.is_dir() or pending_dir.is_symlink():
        return []
    entries = []
    for path in sorted(pending_dir.glob("*.json")):
        if path.is_symlink() or not ID_PATTERN.match(path.stem):
            continue
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def remove_pending(pending_dir: Path, outcome_id: str) -> bool:
    path = pending_path(pending_dir, outcome_id)
    if path.is_symlink():
        raise ValueError(f"Refusing to remove symlinked pending outcome: {path}")
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


# ---------------------------------------------------------------------------
# Spend between two quota snapshots
# ---------------------------------------------------------------------------


def snapshot_windows(provider: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep only what a spend delta needs from a `usage show` provider entry."""
    out = []
    for window in (provider or {}).get("windows") or []:
        if not isinstance(window, dict) or not window.get("id"):
            continue
        used = window.get("usedPercent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            remaining = window.get("remainingPercent")
            if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                continue
            used = 100.0 - float(remaining)
        out.append(
            {
                "id": str(window["id"]),
                "label": clean_token(window.get("label")) or str(window["id"]),
                "usedPercent": float(used),
                "resetsAt": window.get("resetsAt") if isinstance(window.get("resetsAt"), str) else None,
            }
        )
    return out


def spend_between(
    before: List[Dict[str, Any]], after: List[Dict[str, Any]], window_ids: Optional[Iterable[str]] = None
) -> List[Dict[str, Any]]:
    wanted = set(window_ids) if window_ids else None
    earlier = {w["id"]: w for w in before}
    spend = []
    for window in after:
        if wanted is not None and window["id"] not in wanted:
            continue
        start = earlier.get(window["id"])
        if start is None:
            continue
        item: Dict[str, Any] = {"window": window["id"], "label": window["label"]}
        start_reset, end_reset = parse_time(start.get("resetsAt")), parse_time(window.get("resetsAt"))
        rolled = (
            start_reset is not None
            and end_reset is not None
            and (end_reset - start_reset).total_seconds() > RESET_TOLERANCE_SECONDS
        )
        if rolled or window["usedPercent"] < start["usedPercent"] - 0.5:
            item["deltaPercent"] = None
            item["reset"] = True
        else:
            item["deltaPercent"] = round(max(0.0, window["usedPercent"] - start["usedPercent"]), 2)
        spend.append(item)
    return spend


# ---------------------------------------------------------------------------
# Records: build, validate, append, read
# ---------------------------------------------------------------------------


def build_record(
    *,
    machine: str,
    provider: str,
    model: str,
    rating: int,
    now: datetime,
    effort: Optional[str] = None,
    task_class: Optional[str] = None,
    task: Optional[str] = None,
    verdict: Optional[str] = None,
    notes: Optional[str] = None,
    plan: Optional[str] = None,
    started_at: Optional[str] = None,
    spend: Optional[List[Dict[str, Any]]] = None,
    spend_measured: bool = False,
    spend_note: Optional[str] = None,
    concurrent: Optional[int] = None,
    outcome_id: Optional[str] = None,
    tokens: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    record: Dict[str, Any] = {
        "schemaVersion": OUTCOME_SCHEMA_VERSION,
        "id": outcome_id or new_id(),
        "recordedAt": now.isoformat(timespec="seconds"),
        "machine": machine,
        "provider": provider,
        "model": model,
        "effort": effort,
        "taskClass": task_class,
        "task": task,
        "rating": rating,
        "verdict": verdict,
        "notes": notes,
        "plan": plan,
        "startedAt": started_at,
        "durationMinutes": None,
        "spend": spend or [],
        "spendMeasured": spend_measured,
        "spendNote": spend_note,
        "concurrent": concurrent,
        "tokens": tokens,
    }
    started = parse_time(started_at)
    if started is not None:
        record["durationMinutes"] = round(max(0.0, (now - started).total_seconds() / 60.0), 1)
    return normalize_record(record) or record


def normalize_record(raw: Any) -> Optional[Dict[str, Any]]:
    """Whitelist and validate a record read from any machine's file. None if unusable."""
    from t3_route.tokens import normalize_tokens  # tokens imports this module

    if not isinstance(raw, dict) or raw.get("schemaVersion") != OUTCOME_SCHEMA_VERSION:
        return None
    outcome_id = raw.get("id")
    provider, model = clean_token(raw.get("provider")), clean_token(raw.get("model"))
    rating = raw.get("rating")
    recorded = parse_time(raw.get("recordedAt"))
    if not (isinstance(outcome_id, str) and ID_PATTERN.match(outcome_id)) or not provider or not model:
        return None
    if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5 or recorded is None:
        return None
    spend = []
    for item in raw.get("spend") or []:
        if not isinstance(item, dict) or not clean_token(item.get("window")):
            continue
        delta = item.get("deltaPercent")
        if isinstance(delta, bool) or not isinstance(delta, (int, float)) or delta < 0:
            delta = None
        entry = {"window": clean_token(item.get("window")), "label": clean_token(item.get("label")),
                 "deltaPercent": float(delta) if delta is not None else None}
        if item.get("reset") is True:
            entry["reset"] = True
        spend.append(entry)
    duration = raw.get("durationMinutes")
    concurrent = raw.get("concurrent")
    task_class = raw.get("taskClass") if raw.get("taskClass") in TASK_CLASSES else None
    verdict = raw.get("verdict") if raw.get("verdict") in VERDICTS else None
    machine = raw.get("machine") if isinstance(raw.get("machine"), str) and ID_PATTERN.match(raw["machine"]) else None
    return {
        "schemaVersion": OUTCOME_SCHEMA_VERSION,
        "id": outcome_id,
        "recordedAt": raw["recordedAt"],
        "machine": machine,
        "provider": provider,
        "model": model,
        "effort": clean_token(raw.get("effort"), 40),
        "taskClass": task_class,
        "task": clean_text(raw.get("task"), TASK_MAX_CHARS),
        "rating": rating,
        "verdict": verdict,
        "notes": clean_text(raw.get("notes"), NOTES_MAX_CHARS),
        "plan": clean_token(raw.get("plan")),
        "startedAt": raw.get("startedAt") if parse_time(raw.get("startedAt")) else None,
        "durationMinutes": float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0 else None,
        "spend": spend,
        "spendMeasured": raw.get("spendMeasured") is True,
        "spendNote": clean_token(raw.get("spendNote")),
        "concurrent": concurrent if isinstance(concurrent, int) and not isinstance(concurrent, bool) and concurrent >= 0 else None,
        "tokens": normalize_tokens(raw.get("tokens")),
    }


def append_record(outcomes_dir: Path, machine: str, record: Dict[str, Any]) -> Path:
    path = outcomes_dir / f"{machine}.jsonl"
    if is_symlinked(path):
        raise ValueError(f"Refusing to append to a symlinked outcome log: {path}")
    outcomes_dir.mkdir(parents=True, exist_ok=True)
    if is_symlinked(path):
        raise ValueError(f"Refusing to append to a symlinked outcome log: {path}")
    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    try:
        os.write(fd, line)  # one write per record keeps concurrent appends whole
    finally:
        os.close(fd)
    return path


def read_records(outcomes_dir: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every valid record from every machine's file, oldest first, deduplicated by id."""
    warnings: List[str] = []
    if outcomes_dir.is_symlink():
        return [], [f"outcome directory is a symlink; give its real path instead: {outcomes_dir}"]
    if not outcomes_dir.is_dir():
        return [], []
    seen: Dict[str, Dict[str, Any]] = {}
    skipped = 0
    for path in sorted(outcomes_dir.glob("*.jsonl")):
        if path.is_symlink():
            warnings.append(f"skipped symlinked outcome file {path.name}")
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"could not read outcome file {path.name}: {exc.strerror or exc}")
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                record = normalize_record(json.loads(line))
            except json.JSONDecodeError:
                record = None
            if record is None:
                skipped += 1
                continue
            seen.setdefault(record["id"], record)
    if skipped:
        warnings.append(f"skipped {skipped} unreadable outcome line(s)")
    records = sorted(seen.values(), key=lambda r: parse_time(r["recordedAt"]) or datetime.min)
    return records, warnings


def filter_records(
    records: List[Dict[str, Any]],
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    task_class: Optional[str] = None,
    since: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    out = []
    for record in records:
        if provider and record["provider"] != provider:
            continue
        if model and record["model"] != model:
            continue
        if task_class and record["taskClass"] != task_class:
            continue
        if since is not None and (parse_time(record["recordedAt"]) or since) < since:
            continue
        out.append(record)
    return out


def overlapping(records: List[Dict[str, Any]], provider: str, start: Optional[datetime], end: datetime) -> int:
    """Finished delegations on the same provider whose run overlapped [start, end]."""
    if start is None:
        return 0
    count = 0
    for record in records:
        if record["provider"] != provider:
            continue
        other_start, other_end = parse_time(record.get("startedAt")), parse_time(record["recordedAt"])
        if other_start is not None and other_end is not None and other_start < end and other_end > start:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def summarize(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per provider/model/task class, most recently used first."""
    from t3_route.tokens import fresh_input, total_tokens

    groups: Dict[Tuple[str, str, Optional[str]], List[Dict[str, Any]]] = {}
    for record in records:
        groups.setdefault((record["provider"], record["model"], record["taskClass"]), []).append(record)
    rows = []
    for (provider, model, task_class), members in groups.items():
        verdicts = {v: sum(1 for r in members if r["verdict"] == v) for v in VERDICTS}
        windows: Dict[str, Dict[str, Any]] = {}
        for record in members:
            if not record["spendMeasured"]:
                continue
            for item in record["spend"]:
                if item["deltaPercent"] is None:
                    continue
                slot = windows.setdefault(item["window"], {"label": item["label"], "values": []})
                slot["values"].append(item["deltaPercent"])
        spend = [
            {
                "window": window_id,
                "label": slot["label"],
                "medianPercent": round(statistics.median(slot["values"]), 2),
                "maxPercent": round(max(slot["values"]), 2),
                "runs": len(slot["values"]),
            }
            for window_id, slot in windows.items()
        ]
        counted = [r["tokens"] for r in members
                   if r.get("tokens") and r["tokens"]["status"] != "unavailable" and total_tokens(r["tokens"]) is not None]
        median_tokens = None
        if counted:
            median_tokens = {
                "runs": len(counted),
                "totalTokens": int(statistics.median(total_tokens(t) for t in counted)),
                "freshInputTokens": int(statistics.median(fresh_input(t) or 0 for t in counted)),
                "outputTokens": int(statistics.median(t["outputTokens"] for t in counted)),
                "approximateRuns": sum(1 for t in counted if t["status"] == "approximate"),
            }
            aiu = [t["aiu"] for t in counted if t.get("aiu") is not None]
            if aiu:
                median_tokens["aiu"] = round(statistics.median(aiu), 4)
        efforts = sorted({r["effort"] for r in members if r["effort"]})
        last = max(members, key=lambda r: parse_time(r["recordedAt"]) or datetime.min)
        rows.append(
            {
                "provider": provider,
                "model": model,
                "taskClass": task_class,
                "runs": len(members),
                "avgRating": round(sum(r["rating"] for r in members) / len(members), 2),
                "verdicts": {k: v for k, v in verdicts.items() if v},
                "efforts": efforts,
                "medianSpend": spend,
                "medianTokens": median_tokens,
                "plans": sorted({r["plan"] for r in members if r["plan"]}),
                "lastRecordedAt": last["recordedAt"],
                "lastNotes": last["notes"],
            }
        )
    rows.sort(key=lambda r: parse_time(r["lastRecordedAt"]) or datetime.min, reverse=True)
    return rows


def format_spend(spend: List[Dict[str, Any]], key: str = "medianPercent") -> str:
    parts = []
    for item in spend:
        value = item.get(key) if key in item else item.get("deltaPercent")
        if value is None:
            parts.append(f"{item.get('label') or item['window']} reset")
        else:
            parts.append(f"{item.get('label') or item['window']} {value:g}%")
    return ", ".join(parts) or "—"


def format_median_tokens(median: Optional[Dict[str, Any]]) -> str:
    from t3_route.tokens import human

    if not median:
        return "—"
    text = (f"{human(median['totalTokens'])} total, {human(median['freshInputTokens'])} fresh, "
            f"{human(median['outputTokens'])} out")
    if median.get("aiu") is not None:
        text += f", {median['aiu']:g} AIU"
    return text + f" (n={median['runs']})"


def format_verdicts(verdicts: Dict[str, int]) -> str:
    return ", ".join(f"{name} {count}" for name, count in verdicts.items()) or "—"
