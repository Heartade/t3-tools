"""Live quota queries through each provider's own CLI.

T3 Code's caches only move while T3 Code polls them, so stale providers can be
re-read from ``claude``, ``codex``, and ``agy``. None of these calls runs a model.
Only percentages, window names, and reset times are kept: raw CLI output (which
can carry account ids) is never returned, printed, or logged.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional

TIMEOUT_SECONDS = 60


class RefreshError(Exception):
    """Carries a short, non-sensitive error code."""


def find_cli(name: str, t3_home: Path) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidates: List[Path] = [Path.home() / ".local" / "bin" / name]
    if name == "codex":  # T3 Code downloads its own copy, newest version first
        managed = (t3_home / "tools" / "codex").glob("*/bin")
        newest = sorted(managed, key=lambda p: _version_key(p.parent.name), reverse=True)
        candidates.extend(directory / name for directory in newest)
    candidates.extend([Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name])
    for candidate in candidates:
        resolved = shutil.which(str(candidate))
        if resolved:
            return resolved
    raise RefreshError("cli_not_found")


def _version_key(text: str) -> List[int]:
    return [int(part) for part in re.findall(r"\d+", text)]


def _run(cmd: List[str]) -> str:
    with tempfile.TemporaryDirectory() as cwd:
        try:
            proc = subprocess.run(
                cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise RefreshError("cli_timeout")
        except OSError:
            raise RefreshError("cli_exec_error")
    if proc.returncode != 0:
        raise RefreshError(f"cli_exit_{proc.returncode}")
    return proc.stdout


# -- Claude -----------------------------------------------------------------

# Claude Code versions differ: some print "19% used · resets Dec 25 at 5pm (Zone)",
# others add segments and a comma: "21% used · 1h 42m of 5h · resets Dec 25, 5pm (Zone)".
_CLAUDE_LINE = re.compile(
    r"^Current (?P<name>session|week \((?P<scope>[^)]+)\)):\s*(?P<used>\d+(?:\.\d+)?)% used(?P<rest>[^\n]*)$",
    re.MULTILINE,
)
_CLAUDE_RESET = re.compile(
    r"^(?:(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2})(?:,| at) )?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?"
    r"\s?(?P<half>am|pm)(?: \((?P<zone>[^)]+)\))?$"
)
# Without these two windows a reading is incomplete; replacing cached data with it
# would silently drop Claude's main limits.
REQUIRED_CLAUDE_WINDOWS = ("five_hour", "seven_day")


def _claude_reset_text(rest: str) -> Optional[str]:
    for segment in rest.split("·"):
        segment = segment.strip()
        if segment.startswith("resets "):
            return segment[len("resets "):]
    return None
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def parse_claude_reset(text: Optional[str], now: datetime) -> Optional[str]:
    match = _CLAUDE_RESET.match(text.strip()) if text else None
    if not match:
        return None
    zone = None
    if match["zone"]:
        try:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(match["zone"])
        except Exception:  # no tz database (e.g. Windows): assume the local zone
            zone = None
    local_now = now.astimezone(zone)
    hour = int(match["hour"]) % 12 + (12 if match["half"] == "pm" else 0)
    try:
        moment = local_now.replace(hour=hour, minute=int(match["minute"] or 0), second=0, microsecond=0)
        if match["month"]:
            moment = moment.replace(month=_MONTHS.index(match["month"]) + 1, day=int(match["day"]))
            if moment < local_now - timedelta(days=1):
                moment = moment.replace(year=moment.year + 1)
        elif moment < local_now:
            moment += timedelta(days=1)
    except ValueError:
        return None
    return moment.isoformat()


def parse_claude_usage(text: str, now: datetime) -> List[Dict[str, Any]]:
    windows: List[Dict[str, Any]] = []
    for match in _CLAUDE_LINE.finditer(text):
        scope = match["scope"]
        if match["name"] == "session":
            window_id, label, kind, minutes = "five_hour", "Session", "session", 300
        elif scope == "all models":
            window_id, label, kind, minutes = "seven_day", "Weekly", "weekly", 10080
        else:
            window_id = "seven_day_" + re.sub(r"\W+", "_", scope.lower())
            label, kind, minutes = f"Weekly · {scope}", "weekly", 10080
        windows.append({
            "id": window_id, "label": label, "kind": kind, "windowDurationMins": minutes,
            "usedPercent": float(match["used"]),
            "resetsAt": parse_claude_reset(_claude_reset_text(match["rest"]), now),
        })
    return windows


def query_claude(t3_home: Path, now: datetime) -> List[Dict[str, Any]]:
    windows = parse_claude_usage(_run([find_cli("claude", t3_home), "-p", "/usage"]), now)
    found = {w["id"] for w in windows}
    if not all(window_id in found for window_id in REQUIRED_CLAUDE_WINDOWS):
        raise RefreshError("unexpected_output")
    return windows


# -- Antigravity ------------------------------------------------------------


def parse_antigravity_usage(payload: Any) -> List[Dict[str, Any]]:
    try:
        groups = payload["command"]["data"]["groups"]
        windows: List[Dict[str, Any]] = []
        for group in groups:
            for bucket in group["buckets"]:
                weekly = bucket["window"] == "weekly"
                remaining = float(bucket["remaining_fraction"]) * 100.0
                windows.append({
                    "id": str(bucket["id"]),
                    "label": f"{group['name']} · {'Weekly' if weekly else '5-hour'}",
                    "kind": "weekly" if weekly else "session",
                    "windowDurationMins": 10080 if weekly else 300,
                    "usedPercent": 100.0 - remaining,
                    # An untouched window has not started counting down.
                    "resetsAt": bucket.get("reset_time") if remaining < 100.0 else None,
                })
    except (KeyError, TypeError, ValueError):
        raise RefreshError("unexpected_output")
    return windows


def query_antigravity(t3_home: Path, now: datetime) -> List[Dict[str, Any]]:
    output = _run([find_cli("agy", t3_home), "usage", "--json"])
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        raise RefreshError("unexpected_output")
    return parse_antigravity_usage(payload)


# -- Codex ------------------------------------------------------------------


def parse_codex_limits(result: Any) -> List[Dict[str, Any]]:
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    if not isinstance(limits, dict):
        raise RefreshError("unexpected_output")
    windows: List[Dict[str, Any]] = []
    for key in ("primary", "secondary"):
        item = limits.get(key)
        if not isinstance(item, dict):
            continue
        minutes = item.get("windowDurationMins")
        weekly = isinstance(minutes, int) and minutes >= 10080
        resets = item.get("resetsAt")
        windows.append({
            "id": key,
            "label": "Weekly" if weekly else "Session",
            "kind": "weekly" if weekly else "session",
            "windowDurationMins": minutes,
            "usedPercent": item.get("usedPercent"),
            "resetsAt": datetime.fromtimestamp(resets, timezone.utc).isoformat()
            if isinstance(resets, (int, float)) else None,
        })
    return windows


def query_codex(t3_home: Path, now: datetime) -> List[Dict[str, Any]]:
    """Ask ``codex app-server`` (JSON-RPC over stdio) for the account rate limits."""
    exe = find_cli("codex", t3_home)
    try:
        proc = subprocess.Popen(
            [exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        raise RefreshError("cli_exec_error")
    lines: "queue.Queue[Optional[str]]" = queue.Queue()

    def pump() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        for message in (
            {"id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "t3-tools", "version": "1"}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/rateLimits/read"},
        ):
            proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while True:
            try:
                line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise RefreshError("cli_timeout")
            if line is None:
                raise RefreshError("cli_closed")
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(reply, dict) and reply.get("id") == 2:
                if reply.get("error"):
                    raise RefreshError("cli_request_failed")
                return parse_codex_limits(reply.get("result"))
    except OSError:
        raise RefreshError("cli_closed")
    finally:
        proc.kill()
        proc.wait()
        reader.join(timeout=5)
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()  # type: ignore[union-attr]
            except OSError:
                pass


# Keyed by the default providerInstanceId: each CLI reports only its default account.
QUERIES: Dict[str, Callable[[Path, datetime], List[Dict[str, Any]]]] = {
    "claudeAgent": query_claude,
    "codex": query_codex,
    "antigravity": query_antigravity,
}
