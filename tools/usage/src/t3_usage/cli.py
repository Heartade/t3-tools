"""Hourly T3 Code subscription usage-limit logger and daily summary tool.

Collects strictly non-sensitive usage-limit snapshots from T3 Code (via
``t3 usage limits`` when available, falling back to T3 Code's local provider
cache JSON files under ``T3CODE_HOME/caches``, defaulting to ``~/.t3/caches``),
stores append-only hourly JSONL logs partitioned by KST date in a local user
state directory outside Git, and prints a daily Markdown or JSON summary
compatible with ``agent-diary``.

This tool never modifies diary files and never reads, logs, or prints auth
tokens, credentials, emails, workspace IDs, or raw authentication payloads.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time as time_module
from typing import Any, Dict, Iterable, List, Optional, Tuple

from t3_usage import refresh

DEFAULT_STALE_MINUTES = 90.0
KST = timezone(timedelta(hours=9), name="KST")
WEEKDAYS = "월화수목금토일"

# Cache files in T3CODE_HOME/caches (default ~/.t3/caches) that are never provider usage snapshots.
IGNORED_CACHE_FILES = {"codex-local-probe.json"}
IGNORED_CACHE_PREFIXES = ("acp-",)


def default_state_root() -> Path:
    """Return the per-user t3-tools state directory outside any Git repo."""
    override = os.environ.get("T3_TOOLS_STATE_DIR")
    if override:
        return resolve_user_path(override)
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "t3-tools"
        return Path.home() / "AppData" / "Local" / "t3-tools"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        xdg_path = Path(xdg_state).expanduser()
        if xdg_path.is_absolute():
            return xdg_path / "t3-tools"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "t3-tools"
    return Path.home() / ".local" / "state" / "t3-tools"


def default_log_dir() -> Path:
    return default_state_root() / "usage"


def resolve_user_path(raw: str) -> Path:
    """Resolve user-supplied paths relative to T3_TOOLS_CALLER_CWD when set."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        caller_cwd = os.environ.get("T3_TOOLS_CALLER_CWD")
        if caller_cwd:
            return Path(caller_cwd) / path
    return path


def no_symlink(path: Path, root: Path) -> bool:
    """Return True if neither root nor any component from root to path is a symlink."""
    if root.is_symlink():
        return False
    try:
        rel = path.relative_to(root)
    except ValueError:
        return not path.is_symlink()
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def parse_iso_timestamp(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (including trailing 'Z') into KST datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def format_kst_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(KST).replace(microsecond=0).isoformat()


def format_kst_hm(value: Any, base_date: Optional[date] = None) -> str:
    dt = parse_iso_timestamp(value) if not isinstance(value, datetime) else value.astimezone(KST)
    if dt is None:
        return "-"
    if base_date is not None and dt.date() == base_date:
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def format_percent(value: Optional[float]) -> str:
    if value is None:
        return "-"
    rounded = round(float(value), 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{int(round(rounded))}%"
    return f"{rounded:.1f}%"


def to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def clamp_percent(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 2)


def default_target_date(now_kst: datetime) -> date:
    """Follow agent-diary KST 09:00 cutoff: before 09:00 targets yesterday, else today."""
    local = now_kst.astimezone(KST)
    if local.hour < 9:
        return (local - timedelta(days=1)).date()
    return local.date()


def diary_window_bounds(target: date, window_mode: str) -> Tuple[datetime, datetime]:
    if window_mode == "day":
        start = datetime.combine(target, time(0, 0), tzinfo=KST)
    else:
        start = datetime.combine(target, time(6, 0), tzinfo=KST)
    return start, start + timedelta(days=1)


def resolve_t3_home(explicit: Optional[str]) -> Path:
    raw = explicit or os.environ.get("T3CODE_HOME")
    if raw:
        return resolve_user_path(raw)
    return Path.home() / ".t3"


def resolve_log_dir(explicit: Optional[str]) -> Path:
    raw = (
        explicit
        or os.environ.get("T3_TOOLS_USAGE_LOG_DIR")
        or os.environ.get("AGENT_DIARY_USAGE_DIR")
    )
    if raw:
        return resolve_user_path(raw)
    return default_log_dir()


def sanitize_window(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    used = to_float(raw.get("usedPercent"))
    remaining = to_float(raw.get("remainingPercent"))
    if used is None and remaining is not None:
        used = clamp_percent(100.0 - remaining)
    if remaining is None and used is not None:
        remaining = clamp_percent(100.0 - used)
    if used is not None:
        used = clamp_percent(used)
    if remaining is not None:
        remaining = clamp_percent(remaining)

    resets_dt = parse_iso_timestamp(raw.get("resetsAt") or raw.get("resetAt"))
    window_id = str(raw.get("id") or raw.get("label") or "window")
    label = str(raw.get("label") or window_id)
    kind = str(raw.get("kind")) if raw.get("kind") is not None else None
    duration = raw.get("windowDurationMins")
    if not isinstance(duration, int) or isinstance(duration, bool):
        duration = None

    return {
        "id": window_id,
        "kind": kind,
        "label": label,
        "usedPercent": used,
        "remainingPercent": remaining,
        "resetsAt": format_kst_iso(resets_dt),
        "windowDurationMins": duration,
    }


def sanitize_reset_credits(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    count = raw.get("availableCount")
    if not isinstance(count, int) or isinstance(count, bool):
        return None
    expires_dt = parse_iso_timestamp(raw.get("nextExpiresAt"))
    return {
        "availableCount": count,
        "nextExpiresAt": format_kst_iso(expires_dt),
    }


def sanitize_provider_record(
    raw: Dict[str, Any],
    fallback_id: str,
    recorded_at: datetime,
    stale_minutes: float,
    previous_checked: Dict[str, Optional[str]],
) -> Optional[Dict[str, Any]]:
    """Whitelist strictly non-sensitive provider and usage-limit fields."""
    ul = raw.get("usageLimits") if isinstance(raw.get("usageLimits"), dict) else raw
    has_limit_fields = any(
        key in ul for key in ("windows", "needsUsageAccess", "unavailable", "resetCredits")
    )
    if not has_limit_fields:
        return None

    provider_id = str(raw.get("instanceId") or raw.get("id") or fallback_id)
    driver = raw.get("driver") or raw.get("driverKind") or raw.get("provider") or provider_id
    label = str(raw.get("displayName") or raw.get("label") or provider_id)
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        enabled = True
    installed = raw.get("installed")
    if not isinstance(installed, bool):
        installed = None
    status = str(raw.get("status")) if raw.get("status") is not None else None

    checked_dt = parse_iso_timestamp(
        ul.get("checkedAt")
        or ul.get("lastCheckedAt")
        or raw.get("checkedAt")
        or raw.get("lastCheckedAt")
    )
    checked_iso = format_kst_iso(checked_dt)
    age_minutes: Optional[float] = None
    if checked_dt is not None:
        age_minutes = round((recorded_at - checked_dt).total_seconds() / 60.0, 1)
    stale = checked_dt is None or age_minutes is None or age_minutes > stale_minutes

    prev_iso = previous_checked.get(provider_id)
    unchanged = prev_iso is not None and checked_iso is not None and prev_iso == checked_iso

    windows: List[Dict[str, Any]] = []
    raw_windows = ul.get("windows")
    if isinstance(raw_windows, list):
        for item in raw_windows:
            cleaned = sanitize_window(item)
            if cleaned is not None:
                windows.append(cleaned)

    needs_access = bool(ul.get("needsUsageAccess") is True)
    unavailable_reason: Optional[str] = None
    raw_unavailable = ul.get("unavailable")
    if isinstance(raw_unavailable, dict) and raw_unavailable.get("reason") is not None:
        unavailable_reason = str(raw_unavailable["reason"])

    reset_credits = sanitize_reset_credits(ul.get("resetCredits"))

    record: Dict[str, Any] = {
        "id": provider_id,
        "driver": str(driver),
        "label": label,
        "enabled": enabled,
        "installed": installed,
        "status": status,
        "checkedAt": checked_iso,
        "ageMinutes": age_minutes,
        "stale": stale,
        "unchangedFromPrevious": unchanged,
        "windows": windows,
    }
    if needs_access:
        record["needsUsageAccess"] = True
    if unavailable_reason is not None:
        record["unavailableReason"] = unavailable_reason
    if reset_credits is not None:
        record["resetCredits"] = reset_credits
    return record


def extract_cli_provider_items(payload: Any) -> List[Dict[str, Any]]:
    """Normalize possible JSON shapes returned by ``t3 usage limits``."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("providers", "limits", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    envs = payload.get("environments")
    if isinstance(envs, list):
        collected: List[Dict[str, Any]] = []
        for env in envs:
            if not isinstance(env, dict):
                continue
            for key in ("providers", "limits", "items"):
                value = env.get(key)
                if isinstance(value, list):
                    collected.extend(item for item in value if isinstance(item, dict))
        return collected
    return []


def resolve_t3_executable(t3_cmd: str, t3_home: Optional[Path] = None) -> Optional[str]:
    """Resolve the T3 CLI executable across PATH and standard per-OS install locations."""
    if not t3_cmd:
        return None

    has_sep = (
        "/" in t3_cmd
        or os.sep in t3_cmd
        or (os.altsep is not None and os.altsep in t3_cmd)
        or t3_cmd.startswith("~")
    )
    if has_sep:
        candidate = resolve_user_path(t3_cmd)
        return shutil.which(str(candidate))

    found = shutil.which(t3_cmd)
    if found is not None:
        return found

    default_names = {"t3", "t3.exe", "t3.cmd", "t3.bat"} if os.name == "nt" else {"t3"}
    if t3_cmd.lower() not in default_names:
        return None

    candidates: List[Path] = []
    cli_path_env = os.environ.get("T3CODE_CLI_PATH")
    if cli_path_env:
        candidates.append(Path(cli_path_env).expanduser())

    home_dirs: List[Path] = []
    if t3_home is not None:
        home_dirs.append(t3_home)
    default_home = Path.home() / ".t3"
    if default_home not in home_dirs:
        home_dirs.append(default_home)

    if os.name == "nt":
        for base in home_dirs:
            for name in ("t3.cmd", "t3.exe", "t3.bat"):
                candidates.append(base / "bin" / name)
        local_bin = Path.home() / ".local" / "bin"
        for name in ("t3.cmd", "t3.exe", "t3.bat"):
            candidates.append(local_bin / name)
    else:
        for base in home_dirs:
            candidates.append(base / "bin" / "t3")
        candidates.extend(
            [
                Path.home() / ".local" / "bin" / "t3",
                Path("/opt/homebrew/bin/t3"),
                Path("/usr/local/bin/t3"),
            ]
        )

    for cand in candidates:
        resolved = shutil.which(str(cand))
        if resolved is not None:
            return resolved
    return None


def collect_from_cli(
    t3_cmd: str,
    t3_home: Optional[Path],
    recorded_at: datetime,
    stale_minutes: float,
    previous_checked: Dict[str, Optional[str]],
    include_disabled: bool,
    timeout_seconds: int = 15,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    exe = resolve_t3_executable(t3_cmd, t3_home)
    if exe is None:
        return None, "cli_not_found"

    env = os.environ.copy()
    if t3_home is not None:
        env["T3CODE_HOME"] = str(t3_home)

    try:
        proc = subprocess.run(
            [exe, "usage", "limits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return None, "cli_timeout"
    except OSError:
        return None, "cli_exec_error"

    if proc.returncode != 0:
        combined = f"{proc.stdout}\n{proc.stderr}"
        if 'Unexpected positional argument: "limits"' in combined or "Unknown subcommand" in combined:
            return None, "cli_subcommand_unsupported"
        return None, f"cli_exit_{proc.returncode}"

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "cli_invalid_json"

    items = extract_cli_provider_items(payload)
    providers: List[Dict[str, Any]] = []
    for index, raw in enumerate(items):
        cleaned = sanitize_provider_record(
            raw, f"provider-{index}", recorded_at, stale_minutes, previous_checked
        )
        if cleaned is None:
            continue
        if not include_disabled and not cleaned["enabled"]:
            continue
        providers.append(cleaned)
    providers.sort(key=lambda item: (item["label"].casefold(), item["id"]))
    return providers, None


CACHE_READ_RETRY_SECONDS = 0.25
STUB_FIELDS = ("instanceId", "driver", "displayName", "enabled", "installed", "status")


def read_cache_json(entry: Path) -> Any:
    """Parse a cache file, retrying once: T3 may be rewriting it at this moment."""
    for attempt in range(2):
        try:
            return json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if attempt == 0:
                time_module.sleep(CACHE_READ_RETRY_SECONDS)
    return None


def stub_provider_raw(raw: Any, stem: str, reason: str) -> Dict[str, Any]:
    """A provider with no cached quota, kept so a live refresh can still read it."""
    base = {key: raw[key] for key in STUB_FIELDS if isinstance(raw, dict) and key in raw}
    base.setdefault("instanceId", stem)
    base["usageLimits"] = {"windows": [], "unavailable": {"reason": reason}}
    return base


def collect_from_cache(
    t3_home: Path,
    recorded_at: datetime,
    stale_minutes: float,
    previous_checked: Dict[str, Optional[str]],
    include_disabled: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    caches_dir = t3_home / "caches"
    if not caches_dir.exists() or not caches_dir.is_dir():
        return [], "cache_dir_missing"
    if caches_dir.is_symlink():
        raise ValueError(f"Refusing to read symlinked cache directory: {caches_dir}")

    providers: List[Dict[str, Any]] = []
    for entry in sorted(caches_dir.glob("*.json")):
        if entry.name in IGNORED_CACHE_FILES or entry.name.startswith(IGNORED_CACHE_PREFIXES):
            continue
        if not entry.is_file() or not no_symlink(entry, caches_dir):
            continue
        raw = read_cache_json(entry)
        refreshable = entry.stem in refresh.QUERIES
        if not isinstance(raw, dict):
            if not refreshable:
                continue
            # Unreadable even after a retry: keep the provider so `--refresh` can read it live.
            raw = stub_provider_raw(None, entry.stem, "cache_unreadable")
        elif not isinstance(raw.get("usageLimits"), dict):
            if not refreshable:
                continue
            # T3 rewrites provider caches without usage limits until its next usage poll.
            raw = stub_provider_raw(raw, entry.stem, "no_cached_usage")
        cleaned = sanitize_provider_record(
            raw, entry.stem, recorded_at, stale_minutes, previous_checked
        )
        if cleaned is None:
            continue
        if not include_disabled and not cleaned["enabled"]:
            continue
        providers.append(cleaned)

    providers.sort(key=lambda item: (item["label"].casefold(), item["id"]))
    return providers, None


def log_file_for_date(log_dir: Path, day: date) -> Path:
    return log_dir / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.isoformat()}.jsonl"


def read_jsonl_records(path: Path, log_dir: Path) -> List[Dict[str, Any]]:
    if not path.is_file() or not no_symlink(path, log_dir):
        return []
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def load_previous_checked_map(log_dir: Path, now_kst: datetime) -> Dict[str, Optional[str]]:
    """Inspect the latest recorded snapshot (today or yesterday) for checkedAt comparison."""
    if not log_dir.exists() or log_dir.is_symlink():
        return {}
    today = now_kst.astimezone(KST).date()
    for offset in (0, 1):
        path = log_file_for_date(log_dir, today - timedelta(days=offset))
        records = read_jsonl_records(path, log_dir)
        if records:
            latest = records[-1]
            result: Dict[str, Optional[str]] = {}
            for provider in latest.get("providers", []):
                if isinstance(provider, dict) and provider.get("id"):
                    result[str(provider["id"])] = provider.get("checkedAt")
            return result
    return {}


def refresh_providers(
    providers: List[Dict[str, Any]], mode: str, t3_home: Path, recorded_at: datetime, stale_minutes: float
) -> None:
    """Replace cached quota in place with live numbers from each provider's CLI."""
    targets = [p for p in providers
               if p["id"] in refresh.QUERIES and (mode == "all" or p["stale"] or not p["windows"])]
    if not targets:
        return

    def query(provider: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        try:
            raw = refresh.QUERIES[provider["id"]](t3_home, recorded_at)
        except refresh.RefreshError as exc:
            return [], str(exc)
        windows = [w for w in (sanitize_window(item) for item in raw) if w and w["usedPercent"] is not None]
        return windows, None if windows else "no_windows_reported"

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        for provider, (windows, error) in zip(targets, pool.map(query, targets)):
            if error:
                provider["refreshError"] = error
                continue
            for key in ("needsUsageAccess", "unavailableReason", "resetCredits"):
                provider.pop(key, None)
            provider.update(
                windows=windows, checkedAt=format_kst_iso(recorded_at), ageMinutes=0.0,
                stale=False, unchangedFromPrevious=False, refreshed=True,
            )


def take_snapshot(
    source_mode: str,
    t3_cmd: str,
    t3_home: Path,
    stale_minutes: float,
    previous_checked: Dict[str, Optional[str]],
    include_disabled: bool,
    now_kst: Optional[datetime] = None,
    refresh_mode: Optional[str] = None,
) -> Dict[str, Any]:
    recorded_at = (now_kst or datetime.now(KST)).astimezone(KST)
    used_source = source_mode
    fallback_reason: Optional[str] = None
    providers: List[Dict[str, Any]] = []

    if source_mode in ("auto", "cli"):
        cli_providers, cli_err = collect_from_cli(
            t3_cmd=t3_cmd,
            t3_home=t3_home,
            recorded_at=recorded_at,
            stale_minutes=stale_minutes,
            previous_checked=previous_checked,
            include_disabled=include_disabled,
        )
        if cli_providers is not None:
            used_source = "cli"
            providers = cli_providers
        elif source_mode == "cli":
            raise RuntimeError(f"Failed to read usage limits via `{t3_cmd} usage limits`: {cli_err}")
        else:
            fallback_reason = cli_err
            used_source = "cache"
            providers, cache_err = collect_from_cache(
                t3_home=t3_home,
                recorded_at=recorded_at,
                stale_minutes=stale_minutes,
                previous_checked=previous_checked,
                include_disabled=include_disabled,
            )
            if cache_err is not None and not providers:
                raise RuntimeError(
                    f"Both CLI ({cli_err}) and local cache ({cache_err}) failed to return usage limits."
                )
    else:
        used_source = "cache"
        providers, cache_err = collect_from_cache(
            t3_home=t3_home,
            recorded_at=recorded_at,
            stale_minutes=stale_minutes,
            previous_checked=previous_checked,
            include_disabled=include_disabled,
        )
        if cache_err is not None:
            raise RuntimeError(f"Failed to read local T3 cache under {t3_home}: {cache_err}")

    if refresh_mode:
        refresh_providers(providers, refresh_mode, t3_home, recorded_at, stale_minutes)

    snapshot: Dict[str, Any] = {
        "schemaVersion": 1,
        "recordedAt": format_kst_iso(recorded_at),
        "source": used_source,
        "staleAfterMinutes": stale_minutes,
        "providers": providers,
    }
    if fallback_reason is not None:
        snapshot["fallbackReason"] = fallback_reason
    return snapshot


def append_snapshot(log_dir: Path, snapshot: Dict[str, Any]) -> Path:
    if log_dir.is_symlink():
        raise ValueError(f"Refusing to write to symlinked log directory: {log_dir}")
    recorded_dt = parse_iso_timestamp(snapshot.get("recordedAt")) or datetime.now(KST)
    target = log_file_for_date(log_dir, recorded_dt.date())
    if not no_symlink(target, log_dir):
        raise ValueError(f"Refusing to append through symlinked log path: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not no_symlink(target, log_dir):
        raise ValueError(f"Refusing to append to symlinked log file: {target}")
    line = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    with target.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
    return target


def load_snapshots_in_range(
    log_dir: Path, start_kst: datetime, end_kst: datetime
) -> List[Dict[str, Any]]:
    if not log_dir.exists() or log_dir.is_symlink():
        return []
    days: List[date] = []
    cursor = start_kst.date()
    end_day = end_kst.date()
    while cursor <= end_day:
        days.append(cursor)
        cursor += timedelta(days=1)

    matched: List[Tuple[datetime, Dict[str, Any]]] = []
    for day in days:
        path = log_file_for_date(log_dir, day)
        for rec in read_jsonl_records(path, log_dir):
            ts = parse_iso_timestamp(rec.get("recordedAt"))
            if ts is None:
                continue
            if start_kst <= ts < end_kst:
                matched.append((ts, rec))
    matched.sort(key=lambda pair: pair[0])
    return [rec for _, rec in matched]


def summarize_snapshots(
    snapshots: List[Dict[str, Any]],
    target: date,
    window_mode: str,
    start_kst: datetime,
    end_kst: datetime,
) -> Dict[str, Any]:
    sources_used = sorted({str(s.get("source") or "unknown") for s in snapshots})
    stale_snapshot_count = 0

    provider_meta: Dict[str, Dict[str, Any]] = {}
    window_series: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    hourly_rows: List[Dict[str, Any]] = []

    for snap in snapshots:
        recorded_iso = snap.get("recordedAt")
        providers = snap.get("providers") or []
        if any(bool(p.get("stale")) for p in providers if isinstance(p, dict)):
            stale_snapshot_count += 1
        row_cells: Dict[str, str] = {}
        for prov in providers:
            if not isinstance(prov, dict):
                continue
            pid = str(prov.get("id") or "unknown")
            label = str(prov.get("label") or pid)
            meta = provider_meta.setdefault(
                pid,
                {
                    "id": pid,
                    "label": label,
                    "samples": 0,
                    "staleSamples": 0,
                    "distinctChecked": set(),
                    "lastCheckedAt": None,
                    "lastAgeMinutes": None,
                    "lastStale": False,
                    "needsUsageAccess": False,
                    "unavailableReasons": set(),
                    "resetCredits": None,
                },
            )
            meta["label"] = label
            meta["samples"] += 1
            if prov.get("stale"):
                meta["staleSamples"] += 1
            checked = prov.get("checkedAt")
            if isinstance(checked, str):
                meta["distinctChecked"].add(checked)
                meta["lastCheckedAt"] = checked
            meta["lastAgeMinutes"] = prov.get("ageMinutes")
            meta["lastStale"] = bool(prov.get("stale"))
            if prov.get("needsUsageAccess"):
                meta["needsUsageAccess"] = True
            if prov.get("unavailableReason"):
                meta["unavailableReasons"].add(str(prov["unavailableReason"]))
            if prov.get("resetCredits"):
                meta["resetCredits"] = prov["resetCredits"]

            for win in prov.get("windows") or []:
                if not isinstance(win, dict):
                    continue
                wid = str(win.get("id") or win.get("label") or "window")
                key = (pid, wid)
                window_series.setdefault(key, []).append(
                    {
                        "recordedAt": recorded_iso,
                        "checkedAt": checked,
                        "stale": bool(prov.get("stale")),
                        "label": str(win.get("label") or wid),
                        "kind": win.get("kind"),
                        "usedPercent": to_float(win.get("usedPercent")),
                        "remainingPercent": to_float(win.get("remainingPercent")),
                        "resetsAt": win.get("resetsAt"),
                    }
                )
                col_key = f"{label} / {win.get('label') or wid}"
                cell = format_percent(to_float(win.get("remainingPercent")))
                if prov.get("stale"):
                    cell += "*"
                row_cells[col_key] = cell
        hourly_rows.append({"recordedAt": recorded_iso, "cells": row_cells})

    window_summaries: List[Dict[str, Any]] = []
    for (pid, wid), points in sorted(
        window_series.items(),
        key=lambda item: (provider_meta[item[0][0]]["label"].casefold(), item[0][1]),
    ):
        meta = provider_meta[pid]
        valid = [p for p in points if p["remainingPercent"] is not None]
        start_rem = valid[0]["remainingPercent"] if valid else None
        end_rem = valid[-1]["remainingPercent"] if valid else None
        min_rem = min((p["remainingPercent"] for p in valid), default=None)
        max_rem = max((p["remainingPercent"] for p in valid), default=None)

        # Compute estimated consumption and resets using distinct checkedAt points only.
        estimated_consumed: Optional[float] = None
        reset_count = 0
        refreshes = 0
        prev_checked: Optional[str] = None
        prev_used: Optional[float] = None
        prev_resets_at: Optional[str] = None
        for pt in points:
            used = pt["usedPercent"]
            chk = pt["checkedAt"]
            if used is None:
                continue
            if prev_used is None:
                estimated_consumed = 0.0
                prev_used = used
                prev_checked = chk
                prev_resets_at = pt["resetsAt"]
                refreshes = 1
                continue
            if chk is not None and chk == prev_checked:
                continue
            refreshes += 1
            reset_detected = (
                (pt["resetsAt"] is not None and prev_resets_at is not None and pt["resetsAt"] != prev_resets_at)
                or (used < prev_used - 1.0)
            )
            if reset_detected:
                reset_count += 1
                estimated_consumed = (estimated_consumed or 0.0) + used
            elif used > prev_used:
                estimated_consumed = (estimated_consumed or 0.0) + (used - prev_used)
            prev_used = used
            prev_checked = chk
            prev_resets_at = pt["resetsAt"]

        if estimated_consumed is not None:
            estimated_consumed = round(estimated_consumed, 1)

        latest = points[-1]
        window_summaries.append(
            {
                "providerId": pid,
                "providerLabel": meta["label"],
                "windowId": wid,
                "windowLabel": latest["label"],
                "kind": latest["kind"],
                "startRemainingPercent": start_rem,
                "minRemainingPercent": min_rem,
                "maxRemainingPercent": max_rem,
                "endRemainingPercent": end_rem,
                "estimatedConsumedPercent": estimated_consumed,
                "resetCount": reset_count,
                "refreshCount": refreshes,
                "resetsAt": latest["resetsAt"],
                "lastCheckedAt": meta["lastCheckedAt"],
                "lastStale": meta["lastStale"],
                "lastAgeMinutes": meta["lastAgeMinutes"],
            }
        )

    provider_notes: List[Dict[str, Any]] = []
    for pid, meta in sorted(provider_meta.items(), key=lambda kv: kv[1]["label"].casefold()):
        provider_notes.append(
            {
                "id": pid,
                "label": meta["label"],
                "samples": meta["samples"],
                "staleSamples": meta["staleSamples"],
                "distinctChecks": len(meta["distinctChecked"]),
                "lastCheckedAt": meta["lastCheckedAt"],
                "lastAgeMinutes": meta["lastAgeMinutes"],
                "lastStale": meta["lastStale"],
                "needsUsageAccess": meta["needsUsageAccess"],
                "unavailableReasons": sorted(meta["unavailableReasons"]),
                "resetCredits": meta["resetCredits"],
            }
        )

    return {
        "targetDate": target.isoformat(),
        "weekday": WEEKDAYS[target.weekday()],
        "windowMode": window_mode,
        "windowStart": format_kst_iso(start_kst),
        "windowEnd": format_kst_iso(end_kst),
        "snapshotCount": len(snapshots),
        "staleSnapshotCount": stale_snapshot_count,
        "sources": sources_used,
        "windows": window_summaries,
        "providers": provider_notes,
        "hourly": hourly_rows,
    }


def render_summary_markdown(summary: Dict[str, Any], include_hourly: bool = False) -> str:
    target = date.fromisoformat(summary["targetDate"])
    start_dt = parse_iso_timestamp(summary["windowStart"])
    end_dt = parse_iso_timestamp(summary["windowEnd"])
    period = (
        f"{start_dt.strftime('%Y-%m-%d %H:%M')} – {end_dt.strftime('%Y-%m-%d %H:%M')} KST"
        if start_dt and end_dt
        else f"{summary['windowStart']} – {summary['windowEnd']}"
    )

    lines = [
        f"### T3 구독 잔여량 요약 ({summary['targetDate']} ({summary['weekday']}))",
        "",
        f"- 집계 기간: {period}",
        f"- 수집 스냅샷: {summary['snapshotCount']}회"
        + (f" (출처: {', '.join(summary['sources'])})" if summary["sources"] else ""),
    ]

    if summary["snapshotCount"] == 0:
        lines.extend(["", "해당 기간에 기록된 T3 구독 사용량 스냅샷이 없다."])
        return "\n".join(lines)

    if summary["staleSnapshotCount"] > 0:
        lines.append(
            f"- 신선도 주의: 전체 {summary['snapshotCount']}회 중 {summary['staleSnapshotCount']}회 스냅샷에 오래된 캐시(stale) 항목이 포함되었다."
        )

    windows = summary["windows"]
    if windows:
        lines.extend(
            [
                "",
                "| 에이전트 | 한도 창 | 시작 잔여 | 최저 잔여 | 마지막 잔여 | 추정 소모 | 초기화 시각 (KST) | 마지막 확인 (KST) | 상태 |",
                "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |",
            ]
        )
        for win in windows:
            consumed = format_percent(win["estimatedConsumedPercent"])
            if win["resetCount"] > 0 and consumed != "-":
                consumed = f"{consumed} (리셋 {win['resetCount']}회)"
            if win["lastStale"]:
                age = win["lastAgeMinutes"]
                age_text = f", {int(round(age))}분 경과" if isinstance(age, (int, float)) else ""
                state = f"캐시 정체 (갱신 {win['refreshCount']}회{age_text})"
            else:
                state = f"정상 (갱신 {win['refreshCount']}회)"
            lines.append(
                "| {prov} | {wlabel} | {start} | {low} | {end} | {cons} | {rst} | {chk} | {state} |".format(
                    prov=win["providerLabel"],
                    wlabel=win["windowLabel"],
                    start=format_percent(win["startRemainingPercent"]),
                    low=format_percent(win["minRemainingPercent"]),
                    end=format_percent(win["endRemainingPercent"]),
                    cons=consumed,
                    rst=format_kst_hm(win["resetsAt"], target),
                    chk=format_kst_hm(win["lastCheckedAt"], target),
                    state=state,
                )
            )
    else:
        lines.extend(["", "표시할 한도 창 데이터가 없다."])

    notes: List[str] = []
    for prov in summary["providers"]:
        if prov["needsUsageAccess"]:
            notes.append(f"- {prov['label']}: T3 Code에서 사용량 접근 권한(Usage access) 허용이 필요하다.")
        if prov["unavailableReasons"]:
            reasons = ", ".join(prov["unavailableReasons"])
            notes.append(f"- {prov['label']}: 일부 스냅샷에서 조회 불가 상태({reasons})가 기록되었다.")
        rc = prov.get("resetCredits")
        if isinstance(rc, dict) and rc.get("availableCount", 0) > 0:
            exp = format_kst_hm(rc.get("nextExpiresAt"))
            notes.append(
                f"- {prov['label']}: 리셋 크레딧 {rc['availableCount']}개 보유 (다음 만료 {exp} KST)."
            )
    if notes:
        lines.extend(["", *notes])

    if include_hourly and summary["hourly"]:
        columns: List[str] = []
        for row in summary["hourly"]:
            for key in row["cells"]:
                if key not in columns:
                    columns.append(key)
        if columns:
            lines.extend(["", "#### 시간대별 잔여량 (`*` 표시는 캐시 정체)", ""])
            header = "| 기록 시각 (KST) | " + " | ".join(columns) + " |"
            sep = "| --- | " + " | ".join("---:" for _ in columns) + " |"
            lines.extend([header, sep])
            for row in summary["hourly"]:
                ts_label = format_kst_hm(row["recordedAt"], target)
                vals = [row["cells"].get(col, "-") for col in columns]
                lines.append(f"| {ts_label} | " + " | ".join(vals) + " |")

    lines.extend(
        [
            "",
            "> 참고: T3 CLI 및 로컬 캐시는 자체 원격 새로고침을 수행하지 않으므로(`record --refresh`를 쓰지 않은 경우), 무인 구간에서 T3 클라이언트가 비활성이면 `마지막 확인 (KST)` 시각이 정체될 수 있다.",
        ]
    )
    return "\n".join(lines)


def render_snapshot_markdown(snapshot: Dict[str, Any]) -> str:
    recorded_dt = parse_iso_timestamp(snapshot.get("recordedAt"))
    base_day = recorded_dt.date() if recorded_dt else None
    lines = [
        f"### 현재 T3 구독 잔여량 ({snapshot.get('recordedAt')})",
        "",
        f"- 출처: `{snapshot.get('source')}`"
        + (f" (CLI 폴백 사유: `{snapshot['fallbackReason']}`)" if snapshot.get("fallbackReason") else ""),
    ]
    providers = snapshot.get("providers") or []
    if not providers:
        lines.extend(["", "확인된 활성 에이전트 구독 한도 정보가 없다."])
        return "\n".join(lines)

    lines.extend(
        [
            "",
            "| 에이전트 | 한도 창 | 잔여 | 사용 | 초기화 시각 (KST) | 마지막 확인 (KST) | 신선도 |",
            "| --- | --- | ---: | ---: | --- | --- | --- |",
        ]
    )
    for prov in providers:
        fresh = (
            f"정체 ({int(round(prov['ageMinutes']))}분 경과)"
            if prov.get("stale") and isinstance(prov.get("ageMinutes"), (int, float))
            else ("정체" if prov.get("stale") else "신선")
        )
        if prov.get("unchangedFromPrevious"):
            fresh += " · 직전과 동일"
        if prov.get("refreshed"):
            fresh += " · CLI 갱신"
        if prov.get("refreshError"):
            fresh += f" · 갱신 실패({prov['refreshError']})"
        windows = prov.get("windows") or []
        if not windows:
            reason = "권한 필요" if prov.get("needsUsageAccess") else (prov.get("unavailableReason") or "창 없음")
            lines.append(
                f"| {prov['label']} | ({reason}) | - | - | - | {format_kst_hm(prov.get('checkedAt'), base_day)} | {fresh} |"
            )
            continue
        for win in windows:
            lines.append(
                "| {prov} | {wlabel} | {rem} | {used} | {rst} | {chk} | {fresh} |".format(
                    prov=prov["label"],
                    wlabel=win["label"],
                    rem=format_percent(win.get("remainingPercent")),
                    used=format_percent(win.get("usedPercent")),
                    rst=format_kst_hm(win.get("resetsAt"), base_day),
                    chk=format_kst_hm(prov.get("checkedAt"), base_day),
                    fresh=fresh,
                )
            )
    return "\n".join(lines)


def parse_date_arg(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid YYYY-MM-DD date: {value}") from exc


def add_common_arguments(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default_none = argparse.SUPPRESS if suppress_defaults else None
    default_cmd = argparse.SUPPRESS if suppress_defaults else os.environ.get("T3_CLI", "t3")
    parser.add_argument(
        "--log-dir",
        default=default_none,
        help="스냅샷 JSONL 저장 디렉터리 (기본값: OS 사용자 상태 디렉터리 또는 T3_TOOLS_USAGE_LOG_DIR)",
    )
    parser.add_argument(
        "--t3-home",
        default=default_none,
        help="T3 Code 데이터 디렉터리 (기본값: T3CODE_HOME 또는 ~/.t3)",
    )
    parser.add_argument(
        "--t3-cmd",
        default=default_cmd,
        help="t3 CLI 실행 명령 (기본값: T3_CLI 또는 t3)",
    )


def add_refresh_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--refresh",
        nargs="?",
        const="stale",
        choices=("stale", "all"),
        help="claude/codex/agy CLI로 실시간 조회한다: stale(기본, 정체된 프로바이더만) 또는 all",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="t3-tools usage",
        description="T3 Code 에이전트 구독 잔여량 시간별 로거 및 일일 요약 도구",
    )
    add_common_arguments(parser, suppress_defaults=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    rec = subparsers.add_parser("record", help="현재 구독 잔여량 스냅샷을 1회 기록한다")
    add_common_arguments(rec, suppress_defaults=True)
    rec.add_argument(
        "--source",
        choices=("auto", "cli", "cache"),
        default="auto",
        help="조회 출처: auto(CLI 우선 후 로컬 캐시 폴백), cli, cache (기본값: auto)",
    )
    rec.add_argument(
        "--stale-minutes",
        type=float,
        default=DEFAULT_STALE_MINUTES,
        help=f"checkedAt 경과 분이 이 값을 넘으면 stale로 표시 (기본값: {int(DEFAULT_STALE_MINUTES)})",
    )
    rec.add_argument(
        "--include-disabled",
        action="store_true",
        help="비활성화된 프로바이더 캐시도 함께 기록한다",
    )
    rec.add_argument(
        "--skip-if-unchanged",
        action="store_true",
        help="모든 에이전트의 checkedAt이 직전 기록과 동일하면 파일에 추가하지 않는다",
    )
    rec.add_argument(
        "--dry-run",
        action="store_true",
        help="파일에 쓰지 않고 기록될 JSON 스냅샷만 출력한다",
    )
    rec.add_argument("--format", choices=("text", "json"), default="text")
    add_refresh_argument(rec)

    show = subparsers.add_parser("show", help="현재 구독 잔여량을 파일에 쓰지 않고 출력한다")
    add_common_arguments(show, suppress_defaults=True)
    show.add_argument("--source", choices=("auto", "cli", "cache"), default="auto")
    show.add_argument("--stale-minutes", type=float, default=DEFAULT_STALE_MINUTES)
    show.add_argument("--include-disabled", action="store_true")
    show.add_argument("--format", choices=("markdown", "json"), default="markdown")
    add_refresh_argument(show)

    summ = subparsers.add_parser("summary", help="일일 구독 잔여량 요약을 출력한다")
    add_common_arguments(summ, suppress_defaults=True)
    summ.add_argument(
        "--date",
        type=parse_date_arg,
        help="기록 대상일 YYYY-MM-DD (생략 시 agent-diary KST 09:00 규칙 적용)",
    )
    summ.add_argument(
        "--window",
        choices=("diary", "day"),
        default="diary",
        help="집계 기간: diary(대상일 06:00~익일 06:00 KST, 기본값) 또는 day(00:00~24:00 KST)",
    )
    summ.add_argument(
        "--hourly",
        action="store_true",
        help="시간대별 잔여량 추이 표를 함께 출력한다",
    )
    summ.add_argument("--format", choices=("markdown", "json"), default="markdown")

    return parser


def run_command(args: argparse.Namespace) -> int:
    log_dir = resolve_log_dir(args.log_dir)
    t3_home = resolve_t3_home(args.t3_home)
    now_kst = datetime.now(KST)

    if args.command == "record":
        previous = load_previous_checked_map(log_dir, now_kst)
        snapshot = take_snapshot(
            source_mode=args.source,
            t3_cmd=args.t3_cmd,
            t3_home=t3_home,
            stale_minutes=args.stale_minutes,
            previous_checked=previous,
            include_disabled=args.include_disabled,
            now_kst=now_kst,
            refresh_mode=args.refresh,
        )
        if args.dry_run:
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
            return 0
        if (
            args.skip_if_unchanged
            and snapshot["providers"]
            and all(p.get("unchangedFromPrevious") for p in snapshot["providers"])
        ):
            if args.format == "json":
                print(
                    json.dumps(
                        {"recorded": False, "skipped": True, "reason": "unchanged", "snapshot": snapshot},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print("Skipped: all providers have the same checkedAt as the previous snapshot.")
            return 0
        target = append_snapshot(log_dir, snapshot)
        stale_count = sum(1 for p in snapshot["providers"] if p.get("stale"))
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "recorded": True,
                        "skipped": False,
                        "path": str(target),
                        "staleCount": stale_count,
                        "snapshot": snapshot,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"Recorded {len(snapshot['providers'])} providers "
                f"(source={snapshot['source']}, stale={stale_count}) -> {target}"
            )
        return 0

    if args.command == "show":
        previous = load_previous_checked_map(log_dir, now_kst)
        snapshot = take_snapshot(
            source_mode=args.source,
            t3_cmd=args.t3_cmd,
            t3_home=t3_home,
            stale_minutes=args.stale_minutes,
            previous_checked=previous,
            include_disabled=args.include_disabled,
            now_kst=now_kst,
            refresh_mode=args.refresh,
        )
        if args.format == "json":
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        else:
            print(render_snapshot_markdown(snapshot))
        return 0

    if args.command == "summary":
        target = args.date or default_target_date(now_kst)
        start_kst, end_kst = diary_window_bounds(target, args.window)
        snapshots = load_snapshots_in_range(log_dir, start_kst, end_kst)
        summary = summarize_snapshots(snapshots, target, args.window, start_kst, end_kst)
        if args.format == "json":
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(render_summary_markdown(summary, include_hourly=args.hourly))
        return 0

    return 2


def main(argv: Optional[Iterable[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return run_command(args)
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
