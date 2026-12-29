"""Routing inputs for choosing a provider, model, and effort when delegating to agents.

Merges three sources into one report an agent can read in a single call:

1. Live subscription quota from the sibling ``usage`` tool (``t3_usage show
   --format json``), enriched with pace figures (elapsed %, pace slack, near-limit).
2. The models each provider offers, read from T3 Code's provider caches
   (``T3CODE_HOME/caches/*.json``, defaulting to ``~/.t3/caches/*.json``)
   through a strict whitelist: model id, name, default flag, aliases, and
   option ids/values only.
3. A user-maintained routing profile (subscription plan per provider, plus
   optional price, capacity weight, and per-model ratings) stored in the OS user
   state directory, outside Git.

4. A shared outcome log (``route outcome``): quota spent, token counts, and a 1-5
   rating for past delegations per provider/model, from every machine that writes to
   the same outcome directory.

5. A confirmation policy (``route confirm``): picks the user must approve before a
   delegation (by default flagship models, and high-tier models at high effort or above).

Every profile field is optional. When a provider's plan is unknown the report
lists it under ``needsUserInput`` so the agent can ask the user and record the
answer with ``t3-tools route plan set``.

This tool never reads, logs, or prints auth tokens, credentials, emails, or
workspace IDs.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from t3_route import confirm as confirm_policy
from t3_route import outcomes
from t3_route import tokens as token_usage
from t3_route.outcomes import is_symlinked

SCHEMA_VERSION = 1
PROFILE_SCHEMA_VERSION = 1
DEFAULT_STALE_MINUTES = 90.0
DEFAULT_REVIEW_STALE_DAYS = 60
SESSION_FLOOR_PERCENT = 10.0
LONG_WINDOW_FLOOR_PERCENT = 15.0
LONG_WINDOW_MINUTES = 24 * 60
# Pace is noise until a window has run for a while: 1% used in the first hour of a
# week reads as "over pace". A window below this elapsed share reports no pace slack,
# unless it has also used more than this share: heavy early use is a real signal.
EARLY_WINDOW_PERCENT = 5.0
CLEAR = "-"
OUTCOME_GROUP_LIMIT = 40
OUTCOME_MARKDOWN_ROWS = 15

IGNORED_CACHE_FILES = {"codex-local-probe.json"}
IGNORED_CACHE_PREFIXES = ("acp-",)

# tools/route/src/t3_route/cli.py -> tools/usage/src
USAGE_SRC = Path(__file__).resolve().parents[3] / "usage" / "src"

PROVIDER_FIELDS = ("plan", "price", "capacityWeight", "notes")
EFFORT_OPTION_IDS = ("effort", "reasoningEffort", "reasoning_effort", "thought_level")
MODEL_FIELDS = ("tier", "cost", "quotaWindows", "notes")


class UsageError(Exception):
    """Invalid CLI usage (exit code 2)."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def resolve_user_path(raw: str) -> Path:
    """Resolve user-supplied paths relative to T3_TOOLS_CALLER_CWD when set."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        caller_cwd = os.environ.get("T3_TOOLS_CALLER_CWD")
        if caller_cwd:
            return Path(caller_cwd) / path
    return path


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


def resolve_profile_path(explicit: Optional[str]) -> Path:
    raw = explicit or os.environ.get("T3_TOOLS_ROUTE_PROFILE")
    if raw:
        return resolve_user_path(raw)
    return default_state_root() / "route" / "profile.json"


def route_state_dir() -> Path:
    return default_state_root() / "route"


def resolve_outcomes_dir(explicit: Optional[str], profile: Dict[str, Any]) -> Tuple[Path, str]:
    """Return (directory, source). Point it at a synced folder to share outcomes across machines."""
    if explicit:
        return resolve_user_path(explicit), "flag"
    env = os.environ.get("T3_TOOLS_ROUTE_OUTCOMES_DIR")
    if env:
        return resolve_user_path(env), "env"
    if profile.get("outcomesDir"):
        return Path(profile["outcomesDir"]).expanduser(), "profile"
    return route_state_dir() / "outcomes", "default"


def resolve_t3_home(explicit: Optional[str]) -> Path:
    raw = explicit or os.environ.get("T3CODE_HOME")
    if raw:
        return resolve_user_path(raw)
    return Path.home() / ".t3"


# ---------------------------------------------------------------------------
# Small parsers
# ---------------------------------------------------------------------------


def parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def clean_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def clean_rating(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if float(value) != int(value):
        return None
    ivalue = int(value)
    return ivalue if 1 <= ivalue <= 5 else None


def clean_weight(value: Any) -> Optional[float]:
    number = to_float(value)
    if number is None or number <= 0:
        return None
    return number


def clean_windows(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list):
        return None
    items = [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
    return items or None


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


def empty_profile() -> Dict[str, Any]:
    return {"schemaVersion": PROFILE_SCHEMA_VERSION, "reviewedAt": None, "outcomesDir": None,
            "confirmation": confirm_policy.default_policy(), "providers": {}}


def normalize_profile(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Coerce a loaded profile into the canonical shape. Every field is optional."""
    warnings: List[str] = []
    profile = empty_profile()
    if not isinstance(raw, dict):
        warnings.append("profile root is not a JSON object; ignoring its contents")
        return profile, warnings

    reviewed = raw.get("reviewedAt")
    if isinstance(reviewed, str):
        try:
            profile["reviewedAt"] = date.fromisoformat(reviewed).isoformat()
        except ValueError:
            warnings.append(f"profile reviewedAt is not YYYY-MM-DD: {reviewed!r}")

    profile["outcomesDir"] = clean_str(raw.get("outcomesDir"))
    profile["confirmation"], policy_warnings = confirm_policy.normalize_policy(raw.get("confirmation"))
    warnings.extend(policy_warnings)

    providers = raw.get("providers")
    if providers is None:
        return profile, warnings
    if not isinstance(providers, dict):
        warnings.append("profile 'providers' is not an object; ignoring it")
        return profile, warnings

    for provider_id, entry in providers.items():
        if not isinstance(entry, dict):
            warnings.append(f"profile provider {provider_id!r} is not an object; ignoring it")
            continue
        out: Dict[str, Any] = {
            "plan": clean_str(entry.get("plan")),
            "price": clean_str(entry.get("price")),
            "capacityWeight": clean_weight(entry.get("capacityWeight")),
            "notes": clean_str(entry.get("notes")),
            "models": {},
        }
        if entry.get("capacityWeight") is not None and out["capacityWeight"] is None:
            warnings.append(f"{provider_id}: capacityWeight must be a positive number; ignoring it")
        models = entry.get("models")
        if isinstance(models, dict):
            for model_id, rating in models.items():
                if not isinstance(rating, dict):
                    warnings.append(f"{provider_id}/{model_id}: rating is not an object; ignoring it")
                    continue
                cleaned = {
                    "tier": clean_rating(rating.get("tier")),
                    "cost": clean_rating(rating.get("cost")),
                    "quotaWindows": clean_windows(rating.get("quotaWindows")),
                    "notes": clean_str(rating.get("notes")),
                }
                for key in ("tier", "cost"):
                    if rating.get(key) is not None and cleaned[key] is None:
                        warnings.append(f"{provider_id}/{model_id}: {key} must be an integer 1-5; ignoring it")
                out["models"][str(model_id)] = cleaned
        elif models is not None:
            warnings.append(f"{provider_id}: 'models' is not an object; ignoring it")
        profile["providers"][str(provider_id)] = out
    return profile, warnings


def load_profile(path: Path) -> Tuple[Dict[str, Any], List[str], bool]:
    """Return (profile, warnings, exists)."""
    if is_symlinked(path):
        raise ValueError(f"Refusing to read symlinked routing profile: {path}")
    if not path.exists():
        return empty_profile(), [], False
    if not path.is_file():
        raise ValueError(f"Routing profile is not a file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Routing profile is not valid JSON ({path}): {exc}") from exc
    profile, warnings = normalize_profile(raw)
    return profile, warnings, True


def compact(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in entry.items() if value not in (None, {}, [])}


def serialize_profile(profile: Dict[str, Any], today: date) -> Dict[str, Any]:
    providers: Dict[str, Any] = {}
    for provider_id in sorted(profile["providers"]):
        entry = dict(profile["providers"][provider_id])
        models = {
            model_id: compact(rating)
            for model_id, rating in sorted(entry.get("models", {}).items())
            if compact(rating)
        }
        entry["models"] = models
        cleaned = compact(entry)
        if cleaned:
            providers[provider_id] = cleaned
    out: Dict[str, Any] = {"schemaVersion": PROFILE_SCHEMA_VERSION, "reviewedAt": today.isoformat()}
    if profile.get("outcomesDir"):
        out["outcomesDir"] = profile["outcomesDir"]
    policy = confirm_policy.serialize_policy(profile.get("confirmation") or confirm_policy.default_policy())
    if policy:
        out["confirmation"] = policy
    out["providers"] = providers
    return out


def save_profile(path: Path, profile: Dict[str, Any], today: date) -> None:
    if is_symlinked(path):
        raise ValueError(f"Refusing to write routing profile through a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_symlinked(path):
        raise ValueError(f"Refusing to write routing profile through a symlink: {path}")
    payload = json.dumps(serialize_profile(profile, today), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".profile-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def provider_entry(profile: Dict[str, Any], provider_id: str) -> Dict[str, Any]:
    entry = profile["providers"].get(provider_id)
    if entry is None:
        entry = {"plan": None, "price": None, "capacityWeight": None, "notes": None, "models": {}}
        profile["providers"][provider_id] = entry
    return entry


# ---------------------------------------------------------------------------
# Quota (via the usage tool)
# ---------------------------------------------------------------------------


def fetch_usage_snapshot(args: argparse.Namespace) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if getattr(args, "usage_json", None):
        try:
            if args.usage_json == "-":
                text = sys.stdin.read()
            else:
                usage_path = resolve_user_path(args.usage_json)
                if usage_path.is_symlink():
                    return None, "usage_json_symlink_refused"
                text = usage_path.read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, json.JSONDecodeError):
            return None, "usage_json_unreadable"
        return (payload, None) if isinstance(payload, dict) else (None, "usage_json_invalid")

    if not (USAGE_SRC / "t3_usage").is_dir():
        return None, "usage_tool_missing"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(USAGE_SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [
        sys.executable,
        "-m",
        "t3_usage",
        "show",
        "--format",
        "json",
        "--source",
        args.source,
        "--stale-minutes",
        str(args.stale_minutes),
    ]
    if args.t3_home:
        cmd += ["--t3-home", str(resolve_t3_home(args.t3_home))]
    if args.include_disabled:
        cmd.append("--include-disabled")
    if args.refresh:
        cmd += ["--refresh", args.refresh]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=150 if args.refresh else 60, env=env
        )
    except subprocess.TimeoutExpired:
        return None, "usage_timeout"
    except OSError:
        return None, "usage_exec_error"
    if proc.returncode != 0:
        return None, f"usage_exit_{proc.returncode}"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "usage_invalid_json"
    return (payload, None) if isinstance(payload, dict) else (None, "usage_invalid_json")


def enrich_window(window: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    used = to_float(window.get("usedPercent"))
    remaining = to_float(window.get("remainingPercent"))
    if used is None and remaining is not None:
        used = clamp(100.0 - remaining)
    if remaining is None and used is not None:
        remaining = clamp(100.0 - used)
    duration = window.get("windowDurationMins")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        duration = None
    resets = parse_iso(window.get("resetsAt"))
    kind = window.get("kind")
    is_long = kind == "weekly" or (duration is not None and duration >= LONG_WINDOW_MINUTES)

    minutes_until: Optional[float] = None
    elapsed: Optional[float] = None
    slack: Optional[float] = None
    not_started = resets is None and (used or 0.0) == 0.0
    if resets is not None:
        minutes_until = max(0.0, (resets - now).total_seconds() / 60.0)
        if duration:
            elapsed = clamp(100.0 * (1.0 - minutes_until / duration))
    early = (
        not not_started
        and elapsed is not None
        and elapsed < EARLY_WINDOW_PERCENT
        and (used or 0.0) <= EARLY_WINDOW_PERCENT
    )
    if not_started:
        slack = 100.0
    elif elapsed is not None and used is not None and not early:
        slack = elapsed - used

    floor = LONG_WINDOW_FLOOR_PERCENT if is_long else SESSION_FLOOR_PERCENT
    return {
        "id": window.get("id"),
        "kind": kind,
        "label": window.get("label"),
        "usedPercent": used,
        "remainingPercent": remaining,
        "resetsAt": window.get("resetsAt"),
        "windowDurationMins": duration,
        "minutesUntilReset": round(minutes_until, 1) if minutes_until is not None else None,
        "elapsedPercent": round(elapsed, 1) if elapsed is not None else None,
        "paceSlackPercent": round(slack, 1) if slack is not None else None,
        "notStarted": not_started,
        "earlyWindow": early,
        "longWindow": is_long,
        "nearLimit": remaining is not None and remaining < floor,
    }


def pool_name(label: str) -> Optional[str]:
    """'Gemini Models · Weekly' belongs to the separate 'Gemini Models' pool."""
    name, sep, window = label.rpartition(" · ")
    return name if sep and window in ("Weekly", "5-hour") else None


def model_scope(label: str) -> Optional[str]:
    """'Weekly · Fable' is an extra limit that only applies to Fable models."""
    window, sep, name = label.partition(" · ")
    return name if sep and window == "Weekly" else None


def window_minimums(windows: List[Dict[str, Any]]) -> Dict[str, Any]:
    remaining = [w["remainingPercent"] for w in windows if w["remainingPercent"] is not None]
    long_slack = [w["paceSlackPercent"] for w in windows if w["longWindow"] and w["paceSlackPercent"] is not None]
    minimums: Dict[str, Any] = {
        "minRemainingPercent": min(remaining) if remaining else None,
        "minLongWindowPaceSlackPercent": min(long_slack) if long_slack else None,
    }
    if not long_slack and any(w["longWindow"] and w.get("earlyWindow") for w in windows):
        minimums["paceJustStarted"] = True
    return minimums


def summarize_pools(windows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for window in windows:
        name = pool_name(str(window["label"] or ""))
        if name:
            grouped.setdefault(name, []).append(window)
    if len(grouped) < 2:
        return []
    return [
        {
            "name": name,
            "windowIds": [w["id"] for w in members],
            **window_minimums(members),
            "nearLimitWindows": [w["id"] for w in members if w["nearLimit"]],
        }
        for name, members in grouped.items()
    ]


def assign_quota_windows(model: Dict[str, Any], quota: Dict[str, Any]) -> None:
    """Tag a model with the quota windows it draws from. A user rating wins."""
    rated = (model.get("rating") or {}).get("quotaWindows")
    if rated:
        model["quotaWindows"] = rated
        return
    model_id = str(model["id"]).lower()
    pools = quota.get("pools")
    if pools:
        for pool in pools:
            words = re.findall(r"[a-z]+", pool["name"].lower())
            if any(family in words and family in model_id for family in ("gemini", "claude", "gpt")):
                model["quotaPool"] = pool["name"]
                model["quotaWindows"] = pool["windowIds"]
                return
        return
    applies = []
    for window in quota["windows"]:
        scope = model_scope(str(window["label"] or ""))
        if scope is None or scope.lower() in model_id:
            applies.append(window["id"])
    if applies:
        model["quotaWindows"] = applies


def summarize_quota(provider: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    windows = [enrich_window(w, now) for w in provider.get("windows") or [] if isinstance(w, dict)]
    pools = summarize_pools(windows)
    # One number across separate pools would be wrong for every model, so leave it empty.
    shared = [] if pools else [w for w in windows if model_scope(str(w["label"] or "")) is None]
    summary: Dict[str, Any] = {
        "checkedAt": provider.get("checkedAt"),
        "ageMinutes": provider.get("ageMinutes"),
        "stale": bool(provider.get("stale")),
        **window_minimums(shared),
        "nearLimitWindows": [w["id"] for w in windows if w["nearLimit"]],
        "windows": windows,
    }
    if pools:
        summary["pools"] = pools
    for key in ("resetCredits", "needsUsageAccess", "unavailableReason", "refreshed", "refreshError"):
        if provider.get(key) is not None:
            summary[key] = provider[key]
    return summary


# ---------------------------------------------------------------------------
# Model catalog (whitelisted read of T3 Code provider caches)
# ---------------------------------------------------------------------------


def sanitize_option(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        return None
    values: List[Any] = []
    for item in raw.get("options") or []:
        value = item.get("id") if isinstance(item, dict) else item
        if isinstance(value, (str, bool, int, float)):
            values.append(value)
    out: Dict[str, Any] = {"id": raw["id"], "values": values}
    if isinstance(raw.get("type"), str):
        out["type"] = raw["type"]
    current = raw.get("currentValue")
    if isinstance(current, (str, bool, int, float)):
        out["default"] = current
    return out


def sanitize_model(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    slug = raw.get("slug") or raw.get("id")
    if not isinstance(slug, str) or not slug:
        return None
    name = raw.get("name") if isinstance(raw.get("name"), str) else slug
    aliases = [a for a in raw.get("aliases") or [] if isinstance(a, str)]
    caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    options = [o for o in (sanitize_option(d) for d in caps.get("optionDescriptors") or []) if o]
    model: Dict[str, Any] = {"id": slug, "name": name.strip(), "isDefault": raw.get("isDefault") is True}
    if aliases:
        model["aliases"] = aliases
    if options:
        model["options"] = options
    return model


def effort_option(model: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for option in model.get("options") or []:
        if option["id"] in EFFORT_OPTION_IDS and option["values"]:
            return option
    return None


def confirmation_fields(policy: Dict[str, List[str]], model: Dict[str, Any]) -> Dict[str, Any]:
    """`confirm` ('always' | 'high-effort' | None), the efforts that need it, and the default's status."""
    option = effort_option(model) or {}
    default = option.get("default") if isinstance(option.get("default"), str) else None
    result = confirm_policy.check(policy, model["id"], name=model.get("name"), default_effort=default)
    fields: Dict[str, Any] = {"confirm": result["rule"]}
    if result["rule"] == "high-effort":
        fields["confirmEfforts"] = confirm_policy.triggering_efforts(policy, option.get("values") or [])
    if result["rule"]:
        fields["confirmAtDefaultEffort"] = result["needsConfirmation"]
        fields["defaultEffort"] = default
    return fields


def summarize_model(model: Dict[str, Any]) -> Dict[str, Any]:
    """Compact model view: id, name, default flag, and effort levels only."""
    out: Dict[str, Any] = {"id": model["id"], "name": model["name"], "isDefault": model["isDefault"]}
    for option in model.get("options") or []:
        if option["id"] in EFFORT_OPTION_IDS and option["values"]:
            out["effort"] = f"{option['id']}: " + "|".join(str(v) for v in option["values"])
            break
    return out


def collect_model_catalog(t3_home: Path) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    caches = t3_home / "caches"
    if caches.is_symlink():
        return {}, "cache_dir_symlink_refused"
    if not caches.is_dir():
        return {}, "cache_dir_missing"
    catalog: Dict[str, Dict[str, Any]] = {}
    for entry in sorted(caches.glob("*.json")):
        if entry.name in IGNORED_CACHE_FILES or entry.name.startswith(IGNORED_CACHE_PREFIXES):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("models"), list):
            continue
        if not (raw.get("instanceId") or raw.get("driver")):
            continue
        provider_id = str(raw.get("instanceId") or entry.stem)
        models = [m for m in (sanitize_model(item) for item in raw["models"]) if m]
        catalog[provider_id] = {
            "id": provider_id,
            "driver": str(raw.get("driver") or provider_id),
            "label": str(raw.get("displayName") or provider_id),
            "enabled": raw.get("enabled") is not False,
            "status": str(raw["status"]) if isinstance(raw.get("status"), str) else None,
            "modelsIncomplete": raw.get("modelsIncomplete") is True,
            "models": models,
        }
    return catalog, None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def plan_question(label: str) -> str:
    return (
        f"Which subscription plan do you use for {label}? "
        "(Plan name as the provider calls it; answer 'none' if you do not pay for it, "
        "or 'local' for models running on your own hardware.)"
    )


def build_report(
    profile: Dict[str, Any],
    profile_path: Path,
    profile_exists: bool,
    profile_warnings: List[str],
    usage: Optional[Dict[str, Any]],
    usage_error: Optional[str],
    catalog: Dict[str, Dict[str, Any]],
    catalog_error: Optional[str],
    now: datetime,
    include_disabled: bool = False,
    review_stale_days: int = DEFAULT_REVIEW_STALE_DAYS,
    models_detail: str = "summary",
    outcome_records: Optional[List[Dict[str, Any]]] = None,
    outcome_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    warnings: List[str] = list(profile_warnings)
    needs_input: List[Dict[str, Any]] = []

    quota_by_id: Dict[str, Dict[str, Any]] = {}
    if usage is not None:
        for item in usage.get("providers") or []:
            if isinstance(item, dict) and item.get("id"):
                quota_by_id[str(item["id"])] = item
    if usage_error:
        warnings.append(f"quota unavailable ({usage_error}); plans and models are still listed")
    if catalog_error and catalog_error != "cache_dir_missing":
        warnings.append(f"model catalog unavailable ({catalog_error})")

    provider_ids = list(dict.fromkeys(list(quota_by_id) + list(catalog)))
    providers: List[Dict[str, Any]] = []
    for provider_id in provider_ids:
        quota_raw = quota_by_id.get(provider_id)
        cat = catalog.get(provider_id)
        enabled = (quota_raw.get("enabled") if quota_raw else None)
        if enabled is None:
            enabled = cat["enabled"] if cat else True
        if not enabled and not include_disabled:
            continue
        label = (quota_raw or {}).get("label") or (cat or {}).get("label") or provider_id
        status = (quota_raw or {}).get("status") or (cat or {}).get("status")
        entry = profile["providers"].get(provider_id) or {}
        ratings = entry.get("models") or {}
        plan = {key: entry.get(key) for key in PROVIDER_FIELDS}
        plan_known = bool(plan["plan"])
        metered = bool(quota_raw and quota_raw.get("windows"))

        models: List[Dict[str, Any]] = []
        for model in (cat or {}).get("models", []) if models_detail != "none" else []:
            item = dict(model) if models_detail == "full" else summarize_model(model)
            item.update(confirmation_fields(profile["confirmation"], model))
            rating = ratings.get(model["id"])
            item["rating"] = (compact(rating) or None) if rating else None
            models.append(item)

        quota = summarize_quota(quota_raw, now) if quota_raw else None
        if quota:
            for item in models:
                assign_quota_windows(item, quota)

        record: Dict[str, Any] = {
            "id": provider_id,
            "label": label,
            "driver": (quota_raw or {}).get("driver") or (cat or {}).get("driver") or provider_id,
            "enabled": enabled,
            "status": status,
            "subscriptionMetered": metered,
            "plan": plan,
            "planKnown": plan_known,
            "quota": quota,
            "modelsIncomplete": bool(cat and cat["modelsIncomplete"]),
            "models": models,
        }
        providers.append(record)

        if not plan_known:
            needs_input.append(
                {
                    "kind": "plan_unknown",
                    "provider": provider_id,
                    "label": label,
                    "priority": "required" if metered else "optional",
                    "question": plan_question(label),
                    "recordWith": f't3-tools route plan set {provider_id} --plan "<answer>"',
                }
            )
        if record["quota"] and record["quota"]["stale"]:
            warnings.append(
                f"{label}: quota data is stale (checked {record['quota']['ageMinutes']} min ago); "
                "treat remaining % as optimistic"
            )
        if record["quota"] and record["quota"].get("needsUsageAccess"):
            warnings.append(f"{label}: T3 Code needs usage access to report quota")

    providers.sort(key=lambda p: (not p["subscriptionMetered"], p["label"].casefold(), p["id"]))
    needs_input.sort(key=lambda n: (n["priority"] != "required", n["label"].casefold()))

    reviewed = profile.get("reviewedAt")
    review_age: Optional[int] = None
    if reviewed:
        review_age = (now.date() - date.fromisoformat(reviewed)).days
        if review_age > review_stale_days:
            warnings.append(
                f"routing profile last reviewed {review_age} days ago; confirm plans are still current"
            )

    known_ids = {p["id"] for p in providers}
    for provider_id in profile["providers"]:
        if provider_id not in known_ids and provider_id not in catalog:
            warnings.append(f"profile provider {provider_id!r} is not a known T3 Code provider")

    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now.isoformat(timespec="seconds"),
        "profile": {
            "path": str(profile_path),
            "exists": profile_exists,
            "reviewedAt": reviewed,
            "reviewAgeDays": review_age,
        },
        "quotaSource": {
            "source": (usage or {}).get("source"),
            "recordedAt": (usage or {}).get("recordedAt"),
            "fallbackReason": (usage or {}).get("fallbackReason"),
            "error": usage_error,
        },
        "thresholds": {
            "sessionFloorPercent": SESSION_FLOOR_PERCENT,
            "longWindowFloorPercent": LONG_WINDOW_FLOOR_PERCENT,
        },
        "confirmation": {
            "policy": profile["confirmation"],
            "rule": "Ask the user before delegating to a model whose `confirm` is 'always', or 'high-effort' "
                    "at one of its `confirmEfforts` (or at its default effort when `confirmAtDefaultEffort`). "
                    "Check a pick with `t3-tools route confirm check <provider> <model> --effort <value>`.",
        },
        "providers": providers,
        "outcomes": {
            **(outcome_info or {}),
            "records": len(outcome_records or []),
            "groups": outcomes.summarize(outcome_records or [])[:OUTCOME_GROUP_LIMIT],
        },
        "needsUserInput": needs_input,
        "warnings": warnings,
    }


def fmt_pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.0f}%"


def fmt_signed(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:+.0f}"


def render_report_markdown(report: Dict[str, Any]) -> str:
    lines = [f"# Routing inputs ({report['generatedAt']})", ""]
    lines.append("| Provider | Plan | Status | Min remaining | Weekly pace slack | Near limit | Data age |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for p in report["providers"]:
        quota = p["quota"] or {}
        plan = p["plan"]["plan"] or "**unknown**"
        if p["plan"].get("price"):
            plan += f" ({p['plan']['price']})"
        age = quota.get("ageMinutes")
        age_text = "—" if age is None else f"{age:.0f} min" + (" (stale)" if quota.get("stale") else "")
        rows = [(f"{p['label']} · {pool['name']}", pool) for pool in quota.get("pools") or []]
        for name, numbers in rows or [(p["label"], quota)]:
            lines.append(
                f"| {name} (`{p['id']}`) | {plan} | {p['status'] or '—'} | "
                f"{fmt_pct(numbers.get('minRemainingPercent'))} | "
                f"{'just started' if numbers.get('paceJustStarted') else fmt_signed(numbers.get('minLongWindowPaceSlackPercent'))} | "
                f"{', '.join(numbers.get('nearLimitWindows') or []) or '—'} | {age_text} |"
            )
    lines.append("")
    for p in report["providers"]:
        if not p["quota"] or not p["quota"]["windows"]:
            continue
        lines.append(f"## {p['label']} quota windows")
        for w in p["quota"]["windows"]:
            reset = w["resetsAt"] or "not started"
            lines.append(
                f"- {w['label']}: {fmt_pct(w['remainingPercent'])} left, resets {reset}, "
                f"pace slack {'just started' if w.get('earlyWindow') else fmt_signed(w['paceSlackPercent'])}"
            )
        lines.append("")
    lines.append("## Models")
    lines.append("⚠ ask the user first; ⚠high: ask at high effort or above "
                 "(`t3-tools route confirm check <provider> <model> --effort <value>`)")
    for p in report["providers"]:
        if not p["models"]:
            continue
        pools = [pool["name"] for pool in (p["quota"] or {}).get("pools") or []]
        scoped = {
            w["id"]: w["label"]
            for w in (p["quota"] or {}).get("windows") or []
            if model_scope(str(w["label"] or ""))
        }
        names: Dict[Optional[str], List[str]] = {}
        for m in p["models"]:
            text = f"`{m['id']}`" + (" (default)" if m["isDefault"] else "")
            rating = m.get("rating") or {}
            bits = [f"{k} {rating[k]}" for k in ("tier", "cost") if rating.get(k) is not None]
            if bits:
                text += f" [{', '.join(bits)}]"
            if m.get("confirm") == "always":
                text += " ⚠"
            elif m.get("confirm") == "high-effort":
                text += " ⚠high"
                if m.get("confirmAtDefaultEffort"):
                    text += f" (default {m['defaultEffort']})" if m.get("defaultEffort") else " (default effort unknown)"
            extra = [scoped[i] for i in m.get("quotaWindows") or [] if i in scoped]
            if extra:
                text += f" (also limited by {', '.join(extra)})"
            names.setdefault(m.get("quotaPool"), []).append(text)
        for pool, members in names.items():
            title = p["label"] + (f" · {pool or 'pool unknown'}" if pools else "")
            lines.append(f"- {title}: " + ", ".join(members))
    lines.append("")
    groups = (report.get("outcomes") or {}).get("groups") or []
    if groups:
        lines.append(f"## Past outcomes ({report['outcomes']['records']} records; spend is the median quota "
                     "used per run, an upper bound; tokens are the child's own, where counted)")
        lines.extend(render_outcome_table(groups[:OUTCOME_MARKDOWN_ROWS]))
        if len(groups) > OUTCOME_MARKDOWN_ROWS:
            lines.append(f"\n{len(groups) - OUTCOME_MARKDOWN_ROWS} more in `t3-tools route outcome stats`.")
        lines.append("")
    if report["needsUserInput"]:
        lines.append("## Needs user input")
        for item in report["needsUserInput"]:
            lines.append(f"- [{item['priority']}] {item['label']}: plan unknown → `{item['recordWith']}`")
        lines.append("")
    if report["warnings"]:
        lines.append("## Warnings")
        lines.extend(f"- {w}" for w in report["warnings"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_outcome_table(groups: List[Dict[str, Any]]) -> List[str]:
    lines = ["| Provider / model | Class | Runs | Avg rating | Verdicts | Median spend | Median tokens | Efforts |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for g in groups:
        lines.append(
            f"| `{g['provider']}` / `{g['model']}` | {g['taskClass'] or '—'} | {g['runs']} | "
            f"{g['avgRating']:.1f} | {outcomes.format_verdicts(g['verdicts'])} | "
            f"{outcomes.format_spend(g['medianSpend'])} | {outcomes.format_median_tokens(g.get('medianTokens'))} | "
            f"{', '.join(g['efforts']) or '—'} |"
        )
    return lines


def render_outcome_list(records: List[Dict[str, Any]]) -> str:
    if not records:
        return "No outcomes recorded.\n"
    lines = ["| Recorded | Provider / model | Effort | Class | Rating | Verdict | Spend | Tokens | Task |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in records:
        spend = outcomes.format_spend(r["spend"], "deltaPercent") if r["spendMeasured"] else (r["spendNote"] or "not measured")
        lines.append(
            f"| {r['recordedAt'][:16]} | `{r['provider']}` / `{r['model']}` | {r['effort'] or '—'} | "
            f"{r['taskClass'] or '—'} | {r['rating']} | {r['verdict'] or '—'} | {spend} | "
            f"{token_usage.format_tokens(r.get('tokens')) if r.get('tokens') else '—'} | "
            f"{(r['task'] or '').replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"


def render_profile_markdown(profile: Dict[str, Any], path: Path, exists: bool) -> str:
    lines = [f"# Routing profile", "", f"- Path: `{path}`" + ("" if exists else " (not created yet)")]
    lines.append(f"- Reviewed: {profile.get('reviewedAt') or '—'}")
    lines.append("")
    if not profile["providers"]:
        lines.append("No providers configured. Run `t3-tools route setup` or `t3-tools route plan set`.")
        return "\n".join(lines) + "\n"
    lines.append("| Provider | Plan | Price | Capacity weight | Rated models | Notes |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for provider_id, entry in sorted(profile["providers"].items()):
        weight = entry.get("capacityWeight")
        lines.append(
            f"| `{provider_id}` | {entry.get('plan') or '—'} | {entry.get('price') or '—'} | "
            f"{'—' if weight is None else f'{weight:g}'} | {len(entry.get('models') or {})} | "
            f"{entry.get('notes') or ''} |"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Field setters (shared by `plan set`, `model set`, and `setup`)
# ---------------------------------------------------------------------------


def parse_rating_arg(value: str) -> Optional[int]:
    if value.strip() == CLEAR:
        return None
    try:
        number = int(value)
    except ValueError as exc:
        raise UsageError(f"rating must be an integer 1-5 or '{CLEAR}': {value!r}") from exc
    if not 1 <= number <= 5:
        raise UsageError(f"rating must be between 1 and 5: {value!r}")
    return number


def parse_weight_arg(value: str) -> Optional[float]:
    if value.strip() == CLEAR:
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise UsageError(f"capacity weight must be a positive number or '{CLEAR}': {value!r}") from exc
    if number <= 0:
        raise UsageError(f"capacity weight must be positive: {value!r}")
    return number


def parse_text_arg(value: str) -> Optional[str]:
    return None if value.strip() == CLEAR else clean_str(value)


def parse_windows_arg(value: str) -> Optional[List[str]]:
    if value.strip() == CLEAR:
        return None
    return clean_windows([part for part in value.split(",")])


# ---------------------------------------------------------------------------
# Interactive setup
# ---------------------------------------------------------------------------


InputFn = Callable[[str], str]


def ask(input_fn: InputFn, prompt: str, current: Any, parse: Callable[[str], Any]) -> Any:
    shown = "" if current in (None, "") else f" [{current:g}]" if isinstance(current, float) else f" [{current}]"
    while True:
        answer = input_fn(f"{prompt}{shown}: ").strip()
        if answer == "":
            return current
        try:
            return parse(answer)
        except UsageError as exc:
            print(f"  {exc}")


def confirm(input_fn: InputFn, prompt: str, default: bool) -> bool:
    suffix = " [Y/n]: " if default else " [y/N]: "
    while True:
        answer = input_fn(prompt + suffix).strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def describe_quota(provider: Dict[str, Any]) -> str:
    quota = provider.get("quota")
    if not quota or not quota["windows"]:
        return "no quota data"
    parts = [f"{w['label']} {fmt_pct(w['remainingPercent'])} left" for w in quota["windows"]]
    return "; ".join(parts)


def is_interactive() -> bool:
    """Both ends must be a terminal (Windows reports NUL as a tty on stdin alone)."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def run_setup(
    report: Dict[str, Any],
    profile: Dict[str, Any],
    input_fn: Optional[InputFn] = None,
) -> bool:
    """Walk the user through plans (and optionally model ratings). Return True to save."""
    input_fn = input_fn or (lambda prompt: input(prompt))
    print("t3-tools route setup")
    print("Agents use your subscription plans to decide where to send delegated work.")
    print(f"Press Enter to keep the value in [brackets], type '{CLEAR}' to clear it.")
    print("Only the plan matters; price, capacity weight and model ratings are optional.\n")

    for provider in report["providers"]:
        entry = provider_entry(profile, provider["id"])
        tag = "subscription quota tracked" if provider["subscriptionMetered"] else "no quota data"
        print(f"== {provider['label']} ({provider['id']}, {tag})")
        if provider["subscriptionMetered"]:
            print(f"   {describe_quota(provider)}")
        entry["plan"] = ask(input_fn, "   Plan", entry.get("plan"), parse_text_arg)
        if entry["plan"]:
            entry["price"] = ask(input_fn, "   Price, e.g. $20/mo (optional)", entry.get("price"), parse_text_arg)
            entry["capacityWeight"] = ask(
                input_fn,
                "   Capacity weight relative to your other plans (optional)",
                entry.get("capacityWeight"),
                parse_weight_arg,
            )
        print()

    if confirm(input_fn, "Rate individual models too? Agents can choose well without ratings.", False):
        for provider in report["providers"]:
            if not provider["models"]:
                continue
            if not confirm(input_fn, f"Rate {provider['label']} models ({len(provider['models'])})?", False):
                continue
            ratings = provider_entry(profile, provider["id"]).setdefault("models", {})
            for model in provider["models"]:
                rating = ratings.setdefault(
                    model["id"], {"tier": None, "cost": None, "quotaWindows": None, "notes": None}
                )
                print(f"   {model['name']} ({model['id']})")
                rating["tier"] = ask(input_fn, "     Tier 1-5 (capability)", rating.get("tier"), parse_rating_arg)
                rating["cost"] = ask(input_fn, "     Cost 1-5 (quota burn)", rating.get("cost"), parse_rating_arg)
        print()

    print("Summary:")
    for provider in report["providers"]:
        entry = profile["providers"].get(provider["id"]) or {}
        print(f"  {provider['label']}: {entry.get('plan') or 'unknown'}")
    return confirm(input_fn, "Save?", True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_common_arguments(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default_none = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--profile",
        default=default_none,
        help="Routing profile path (default: T3_TOOLS_ROUTE_PROFILE or <state dir>/route/profile.json)",
    )
    parser.add_argument(
        "--t3-home",
        default=default_none,
        help="T3 Code data directory (default: T3CODE_HOME or ~/.t3)",
    )
    parser.add_argument(
        "--outcomes-dir",
        default=default_none,
        help="Shared outcome log directory (default: T3_TOOLS_ROUTE_OUTCOMES_DIR, the profile's "
             "outcomesDir, or <state dir>/route/outcomes)",
    )


def add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source", choices=("auto", "cli", "cache"), default="auto",
                        help="Quota source passed to `usage show` (default: auto)")
    parser.add_argument("--stale-minutes", type=float, default=DEFAULT_STALE_MINUTES,
                        help=f"Quota older than this is marked stale (default: {int(DEFAULT_STALE_MINUTES)})")
    parser.add_argument("--include-disabled", action="store_true", help="Include disabled providers")
    refresh = parser.add_mutually_exclusive_group()
    refresh.add_argument("--refresh", nargs="?", const="all", default="all", choices=("stale", "all"),
                         help="Which providers to query live via the claude/codex/agy CLIs (default: all)")
    refresh.add_argument("--no-refresh", dest="refresh", action="store_const", const=None,
                         help="Read cached quota only")
    parser.add_argument("--models", choices=("summary", "full", "none"), default="summary",
                        help="Model detail: summary (id, name, default, effort levels), full (all options), none")
    parser.add_argument("--usage-json", help="Read quota from this `usage show --format json` file ('-' = stdin)")
    parser.add_argument("--now", help=argparse.SUPPRESS)


def add_snapshot_arguments(parser: argparse.ArgumentParser) -> None:
    """Quota read for `outcome start/finish`: live by default, since spend is a difference."""
    parser.add_argument("--source", choices=("auto", "cli", "cache"), default="auto", help=argparse.SUPPRESS)
    parser.add_argument("--stale-minutes", type=float, default=DEFAULT_STALE_MINUTES, help=argparse.SUPPRESS)
    parser.add_argument("--no-refresh", dest="refresh", action="store_const", const=None, default="all",
                        help="Use cached quota (spend is then recorded as not measured)")
    parser.add_argument("--usage-json", help=argparse.SUPPRESS)
    parser.add_argument("--now", help=argparse.SUPPRESS)
    parser.set_defaults(include_disabled=True)


def add_token_arguments(parser: argparse.ArgumentParser, *, window: bool) -> None:
    """Where to read the child's own token counts (all repeatable, all local to this machine)."""
    group = parser.add_argument_group("token counts (the child's own usage, read on this machine)")
    group.add_argument("--thread", action="append", default=[], metavar="ID",
                       help="T3 thread id of a delegate_task child (Claude, Codex, Antigravity; "
                            "GitHub Copilot via its own store)")
    group.add_argument("--claude-agent", action="append", default=[], metavar="ID",
                       help="Claude Code subagent id (the agentId an Agent call returns)")
    group.add_argument("--codex-session", action="append", default=[], metavar="ID_OR_NAME",
                       help="Codex session id, or a spawn_agent subagent's nickname")
    group.add_argument("--copilot-session", action="append", default=[], metavar="ID",
                       help="GitHub Copilot CLI session id")
    if window:
        group.add_argument("--copilot-window", action="store_true",
                           help="Every Copilot request since the start (approximate)")
    parser.add_argument("--claude-home", help=argparse.SUPPRESS)
    parser.add_argument("--codex-home", help=argparse.SUPPRESS)
    parser.add_argument("--copilot-home", help=argparse.SUPPRESS)


def add_outcome_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", help="Only this providerInstanceId")
    parser.add_argument("--model", help="Only this model id")
    parser.add_argument("--task-class", choices=outcomes.TASK_CLASSES, help="Only this task class")
    parser.add_argument("--days", type=float, help="Only records from the last N days")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--now", help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="t3-tools route",
        description="Routing inputs (quota, plans, models) for choosing where to delegate agent work",
    )
    add_common_arguments(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    inputs = sub.add_parser("inputs", help="Print merged quota, plan, and model data for routing decisions")
    add_common_arguments(inputs, suppress_defaults=True)
    add_report_arguments(inputs)
    inputs.add_argument("--format", choices=("markdown", "json"), default="markdown")

    setup = sub.add_parser("setup", help="Interactively record subscription plans (and optional model ratings)")
    add_common_arguments(setup, suppress_defaults=True)
    add_report_arguments(setup)

    plan = sub.add_parser("plan", help="Show or edit subscription plans per provider")
    add_common_arguments(plan, suppress_defaults=True)
    plan_sub = plan.add_subparsers(dest="plan_command", required=True)
    plan_show = plan_sub.add_parser("show", help="Show the routing profile")
    add_common_arguments(plan_show, suppress_defaults=True)
    plan_show.add_argument("--format", choices=("markdown", "json"), default="markdown")
    plan_set = plan_sub.add_parser("set", help=f"Set plan fields for a provider ('{CLEAR}' clears a field)")
    add_common_arguments(plan_set, suppress_defaults=True)
    plan_set.add_argument("provider", help="providerInstanceId, e.g. claudeAgent, codex, antigravity")
    plan_set.add_argument("--plan", help="Plan name as the provider calls it, 'none', or 'local'")
    plan_set.add_argument("--price", help="Optional price, e.g. '$200/mo'")
    plan_set.add_argument("--capacity-weight", help="Optional capacity relative to your other plans")
    plan_set.add_argument("--notes", help="Optional free-text notes")
    plan_set.add_argument("--format", choices=("text", "json"), default="text")
    plan_unset = plan_sub.add_parser("unset", help="Remove a provider (plan and model ratings) from the profile")
    add_common_arguments(plan_unset, suppress_defaults=True)
    plan_unset.add_argument("provider")
    plan_unset.add_argument("--format", choices=("text", "json"), default="text")

    model = sub.add_parser("model", help="Edit optional per-model ratings")
    add_common_arguments(model, suppress_defaults=True)
    model_sub = model.add_subparsers(dest="model_command", required=True)
    model_set = model_sub.add_parser("set", help=f"Set rating fields for a model ('{CLEAR}' clears a field)")
    add_common_arguments(model_set, suppress_defaults=True)
    model_set.add_argument("provider")
    model_set.add_argument("model", help="Model id as listed by `route inputs` or orchestrator_capabilities")
    model_set.add_argument("--tier", help="Capability 1-5")
    model_set.add_argument("--cost", help="Relative quota burn 1-5")
    model_set.add_argument("--windows", help="Comma-separated quota window ids this model draws from")
    model_set.add_argument("--notes", help="Optional free-text notes (strengths, weaknesses)")
    model_set.add_argument("--format", choices=("text", "json"), default="text")
    model_unset = model_sub.add_parser("unset", help="Remove a model's ratings")
    add_common_arguments(model_unset, suppress_defaults=True)
    model_unset.add_argument("provider")
    model_unset.add_argument("model")
    model_unset.add_argument("--format", choices=("text", "json"), default="text")

    confirm_parser = sub.add_parser("confirm", help="Which picks need the user's confirmation before delegating")
    add_common_arguments(confirm_parser, suppress_defaults=True)
    confirm_sub = confirm_parser.add_subparsers(dest="confirm_command", required=True)
    confirm_show = confirm_sub.add_parser("show", help="Show the confirmation policy")
    add_common_arguments(confirm_show, suppress_defaults=True)
    confirm_show.add_argument("--format", choices=("text", "json"), default="text")
    confirm_set = confirm_sub.add_parser(
        "set", help=f"Change the policy: comma-separated words, 'none' for an empty list, '{CLEAR}' for the default")
    add_common_arguments(confirm_set, suppress_defaults=True)
    confirm_set.add_argument("--always", help="Model families that always need confirmation (default: carbon,astra,fable)")
    confirm_set.add_argument("--high-effort", help="Families that need it at high effort or above (default: neon,sol,opus)")
    confirm_set.add_argument("--efforts", help="Effort values that count as high or above "
                                               "(default: high,xhigh,max,ultra,ultrathink,persistent)")
    confirm_set.add_argument("--format", choices=("text", "json"), default="text")
    confirm_check = confirm_sub.add_parser("check", help="Does this provider/model/effort need the user's confirmation?")
    add_common_arguments(confirm_check, suppress_defaults=True)
    confirm_check.add_argument("provider", help="providerInstanceId")
    confirm_check.add_argument("model", help="Model id")
    confirm_check.add_argument("--effort", help="Effort option value; omitted = the model's default effort")
    confirm_check.add_argument("--format", choices=("text", "json"), default="text")

    outcome = sub.add_parser("outcome", help="Record and read delegation outcomes (quota spent, 1-5 rating)")
    add_common_arguments(outcome, suppress_defaults=True)
    outcome_sub = outcome.add_subparsers(dest="outcome_command", required=True)

    def outcome_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        child = outcome_sub.add_parser(name, help=help_text)
        add_common_arguments(child, suppress_defaults=True)
        return child

    start = outcome_parser("start", "Snapshot quota before a delegation; prints an outcome id")
    start.add_argument("provider", help="providerInstanceId the child runs on")
    start.add_argument("model", help="Model id the child runs")
    start.add_argument("--effort", help="Effort option value, e.g. medium")
    start.add_argument("--task-class", choices=outcomes.TASK_CLASSES)
    start.add_argument("--task", help=f"One-line task summary, no secrets or names (max {outcomes.TASK_MAX_CHARS} chars)")
    start.add_argument("--format", choices=("text", "json"), default="text")
    add_snapshot_arguments(start)

    finish = outcome_parser("finish", "Rate a started delegation and record the quota it spent")
    finish.add_argument("id", help="Outcome id printed by `outcome start`")
    finish.add_argument("--rating", type=int, choices=range(1, 6), required=True, metavar="1-5",
                        help="Quality of the result: 1 unusable, 3 usable with fixes, 5 excellent")
    finish.add_argument("--verdict", choices=outcomes.VERDICTS,
                        help="Fit for this task: too-expensive (a cheaper pick would do), adequate, too-weak")
    finish.add_argument("--notes", help=f"Optional one-line notes (max {outcomes.NOTES_MAX_CHARS} chars)")
    finish.add_argument("--format", choices=("text", "json"), default="text")
    add_snapshot_arguments(finish)
    add_token_arguments(finish, window=True)

    cancel = outcome_parser("cancel", "Drop a started delegation without recording it")
    cancel.add_argument("id")
    cancel.add_argument("--format", choices=("text", "json"), default="text")

    add = outcome_parser("add", "Record an outcome without a start snapshot")
    add.add_argument("provider")
    add.add_argument("model")
    add.add_argument("--rating", type=int, choices=range(1, 6), required=True, metavar="1-5")
    add.add_argument("--verdict", choices=outcomes.VERDICTS)
    add.add_argument("--effort")
    add.add_argument("--task-class", choices=outcomes.TASK_CLASSES)
    add.add_argument("--task")
    add.add_argument("--notes")
    add.add_argument("--spent", help="Quota used, as window=percent pairs, e.g. seven_day=3,five_hour=12")
    add.add_argument("--format", choices=("text", "json"), default="text")
    add.add_argument("--now", help=argparse.SUPPRESS)
    add_token_arguments(add, window=False)

    tokens = outcome_parser("tokens", "Show a child's token counts without recording anything")
    tokens.add_argument("--since", help="Only usage from this ISO 8601 time on (required by --copilot-window)")
    tokens.add_argument("--format", choices=("text", "json"), default="text")
    tokens.add_argument("--now", help=argparse.SUPPRESS)
    add_token_arguments(tokens, window=True)

    pending = outcome_parser("pending", "List started, unfinished delegations on this machine")
    pending.add_argument("--format", choices=("markdown", "json"), default="markdown")

    listing = outcome_parser("list", "List recorded outcomes, newest first")
    add_outcome_filters(listing)
    listing.add_argument("--limit", type=int, default=20, help="Most records to show (default: 20; 0 = all)")

    stats = outcome_parser("stats", "Average rating, verdicts, and median spend per provider/model/task class")
    add_outcome_filters(stats)

    where = outcome_parser("dir", f"Show the outcome directory, or save one in the profile ('{CLEAR}' clears)")
    where.add_argument("path", nargs="?", help="Directory to store outcomes in, e.g. a synced folder")
    where.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def resolve_now(args: argparse.Namespace) -> datetime:
    raw = getattr(args, "now", None)
    if raw:
        parsed = parse_iso(raw)
        if parsed is None:
            raise UsageError(f"--now must be an ISO 8601 timestamp: {raw!r}")
        return parsed
    return datetime.now(timezone.utc).astimezone()


def gather_report(args: argparse.Namespace, profile_path: Path) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    profile, profile_warnings, exists = load_profile(profile_path)
    now = resolve_now(args)
    usage, usage_error = fetch_usage_snapshot(args)
    catalog, catalog_error = collect_model_catalog(resolve_t3_home(args.t3_home))
    outcomes_dir, source = resolve_outcomes_dir(args.outcomes_dir, profile)
    records, outcome_warnings = outcomes.read_records(outcomes_dir)
    report = build_report(
        profile, profile_path, exists, profile_warnings + outcome_warnings, usage, usage_error, catalog,
        catalog_error, now, include_disabled=args.include_disabled, models_detail=args.models,
        outcome_records=records, outcome_info={"dir": str(outcomes_dir), "dirSource": source},
    )
    return report, profile


def emit_change(args: argparse.Namespace, message: str, payload: Dict[str, Any]) -> None:
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(message)


def known_provider_ids(args: argparse.Namespace) -> Optional[set]:
    catalog, error = collect_model_catalog(resolve_t3_home(args.t3_home))
    return None if error else set(catalog)


def run_command(args: argparse.Namespace) -> int:
    profile_path = resolve_profile_path(args.profile)
    today = datetime.now().date()

    if args.command == "inputs":
        report, _ = gather_report(args, profile_path)
        if args.format == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(render_report_markdown(report), end="")
        return 0

    if args.command == "setup":
        if not is_interactive():
            print("error: `route setup` is interactive and needs a terminal; "
                  "use `t3-tools route plan set <provider> --plan <name>` instead", file=sys.stderr)
            return 2
        report, profile = gather_report(args, profile_path)
        try:
            save = run_setup(report, profile)
        except (EOFError, KeyboardInterrupt):
            print("\nAborted; nothing saved.", file=sys.stderr)
            return 1
        if not save:
            print("Not saved.")
            return 0
        save_profile(profile_path, profile, today)
        print(f"Saved {profile_path}")
        return 0

    profile, warnings, exists = load_profile(profile_path)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    if args.command == "plan":
        if args.plan_command == "show":
            if args.format == "json":
                print(json.dumps({"path": str(profile_path), "exists": exists, **serialize_profile(profile, today),
                                  "reviewedAt": profile.get("reviewedAt")}, ensure_ascii=False, indent=2))
            else:
                print(render_profile_markdown(profile, profile_path, exists), end="")
            return 0
        if args.plan_command == "set":
            updates = {
                "plan": (args.plan, parse_text_arg),
                "price": (args.price, parse_text_arg),
                "capacityWeight": (args.capacity_weight, parse_weight_arg),
                "notes": (args.notes, parse_text_arg),
            }
            if all(value is None for value, _ in updates.values()):
                raise UsageError("nothing to set; pass --plan, --price, --capacity-weight, or --notes")
            parsed = {key: parse(value) for key, (value, parse) in updates.items() if value is not None}
            known = known_provider_ids(args)
            if known is not None and args.provider not in known:
                print(f"warning: {args.provider!r} is not a provider in T3 Code's caches "
                      f"(known: {', '.join(sorted(known))})", file=sys.stderr)
            entry = provider_entry(profile, args.provider)
            entry.update(parsed)
            save_profile(profile_path, profile, today)
            emit_change(args, f"Updated {args.provider} in {profile_path}",
                        {"updated": True, "path": str(profile_path), "provider": args.provider,
                         "entry": compact({k: entry.get(k) for k in PROVIDER_FIELDS})})
            return 0
        if args.plan_command == "unset":
            removed = profile["providers"].pop(args.provider, None) is not None
            if removed:
                save_profile(profile_path, profile, today)
            emit_change(args, f"{'Removed' if removed else 'No entry for'} {args.provider}",
                        {"removed": removed, "path": str(profile_path), "provider": args.provider})
            return 0

    if args.command == "model":
        if args.model_command == "set":
            updates = {
                "tier": (args.tier, parse_rating_arg),
                "cost": (args.cost, parse_rating_arg),
                "quotaWindows": (args.windows, parse_windows_arg),
                "notes": (args.notes, parse_text_arg),
            }
            if all(value is None for value, _ in updates.values()):
                raise UsageError("nothing to set; pass --tier, --cost, --windows, or --notes")
            parsed = {key: parse(value) for key, (value, parse) in updates.items() if value is not None}
            ratings = provider_entry(profile, args.provider).setdefault("models", {})
            rating = ratings.setdefault(args.model, {"tier": None, "cost": None, "quotaWindows": None, "notes": None})
            rating.update(parsed)
            save_profile(profile_path, profile, today)
            emit_change(args, f"Updated {args.provider}/{args.model} in {profile_path}",
                        {"updated": True, "path": str(profile_path), "provider": args.provider,
                         "model": args.model, "rating": compact(rating)})
            return 0
        if args.model_command == "unset":
            ratings = (profile["providers"].get(args.provider) or {}).get("models") or {}
            removed = ratings.pop(args.model, None) is not None
            if removed:
                save_profile(profile_path, profile, today)
            emit_change(args, f"{'Removed' if removed else 'No rating for'} {args.provider}/{args.model}",
                        {"removed": removed, "path": str(profile_path), "provider": args.provider,
                         "model": args.model})
            return 0

    if args.command == "outcome":
        return run_outcome(args, profile, profile_path, today)

    if args.command == "confirm":
        return run_confirm(args, profile, profile_path, today)

    return 2


def parse_words_arg(value: str, key: str) -> List[str]:
    if value.strip() == CLEAR:
        return list(confirm_policy.DEFAULT_POLICY[key])
    if value.strip().lower() == "none":
        return []
    words = confirm_policy.clean_words([part for part in value.split(",") if part.strip()])
    if words is None:
        raise UsageError(f"expected comma-separated plain words, 'none', or '{CLEAR}': {value!r}")
    return words


def describe_policy(policy: Dict[str, List[str]]) -> str:
    def join(values: List[str]) -> str:
        return ", ".join(values) or "none"
    return (f"Always ask: {join(policy['always'])}\n"
            f"Ask at high effort or above: {join(policy['highEffort'])}\n"
            f"Efforts that count as high or above: {join(policy['efforts'])}")


def run_confirm(args: argparse.Namespace, profile: Dict[str, Any], profile_path: Path, today: date) -> int:
    policy = profile["confirmation"]
    if args.confirm_command == "show":
        emit_change(args, describe_policy(policy),
                    {"policy": policy, "default": confirm_policy.default_policy(), "path": str(profile_path)})
        return 0
    if args.confirm_command == "set":
        updates = {"always": args.always, "highEffort": args.high_effort, "efforts": args.efforts}
        if all(value is None for value in updates.values()):
            raise UsageError("nothing to set; pass --always, --high-effort, or --efforts")
        for key, value in updates.items():
            if value is not None:
                policy[key] = parse_words_arg(value, key)
        save_profile(profile_path, profile, today)
        emit_change(args, f"Updated the confirmation policy in {profile_path}\n{describe_policy(policy)}",
                    {"updated": True, "path": str(profile_path), "policy": policy})
        return 0
    # check
    catalog, _ = collect_model_catalog(resolve_t3_home(args.t3_home))
    model = next((m for m in (catalog.get(args.provider) or {}).get("models", []) if m["id"] == args.model), None)
    option = effort_option(model) if model else None
    default = option.get("default") if option and isinstance(option.get("default"), str) else None
    if args.effort and option and args.effort not in [str(v) for v in option["values"]]:
        print(f"warning: {args.model} does not list effort {args.effort!r} "
              f"(it offers {', '.join(str(v) for v in option['values'])})", file=sys.stderr)
    result = confirm_policy.check(policy, args.model, name=(model or {}).get("name"), effort=args.effort,
                           default_effort=default)
    result["provider"] = args.provider
    result["modelKnown"] = model is not None
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["needsConfirmation"]:
        print(f"ask the user first: {result['reason']}")
    else:
        print("no confirmation needed")
    return 0


# ---------------------------------------------------------------------------
# `route outcome`
# ---------------------------------------------------------------------------


def usage_provider(usage: Optional[Dict[str, Any]], provider_id: str) -> Optional[Dict[str, Any]]:
    for item in (usage or {}).get("providers") or []:
        if isinstance(item, dict) and item.get("id") == provider_id:
            return item
    return None


def model_quota_windows(
    provider: Dict[str, Any], provider_id: str, model: str, profile: Dict[str, Any], now: datetime
) -> Optional[List[str]]:
    """The windows a model draws from, as `inputs` assigns them (None = all windows)."""
    rating = ((profile["providers"].get(provider_id) or {}).get("models") or {}).get(model)
    item: Dict[str, Any] = {"id": model, "rating": rating}
    assign_quota_windows(item, summarize_quota(provider, now))
    return item.get("quotaWindows")


def parse_spent_arg(value: str) -> List[Dict[str, Any]]:
    spend = []
    for part in value.split(","):
        window, sep, number = part.strip().partition("=")
        try:
            delta = float(number.strip().rstrip("%")) if sep else None
        except ValueError:
            delta = None
        if not window.strip() or delta is None or delta < 0:
            raise UsageError(f"--spent takes window=percent pairs, e.g. seven_day=3,five_hour=12: {value!r}")
        spend.append({"window": window.strip(), "label": None, "deltaPercent": delta})
    return spend


def outcome_text_args(args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "effort": outcomes.clean_token(getattr(args, "effort", None), 40),
        "task_class": getattr(args, "task_class", None),
        "task": outcomes.clean_text(getattr(args, "task", None), outcomes.TASK_MAX_CHARS),
    }


def describe_record(record: Dict[str, Any]) -> str:
    spend = (outcomes.format_spend(record["spend"], "deltaPercent") if record["spendMeasured"]
             else f"spend not measured ({record['spendNote'] or 'no data'})")
    tokens = f"; {token_usage.format_tokens(record['tokens'])}" if record.get("tokens") else ""
    return (f"Recorded {record['provider']}/{record['model']}: rating {record['rating']}"
            f"{', ' + record['verdict'] if record['verdict'] else ''}; {spend}{tokens}")


def wants_tokens(args: argparse.Namespace) -> bool:
    return bool(args.thread or args.claude_agent or args.codex_session or args.copilot_session
                or getattr(args, "copilot_window", False))


def collect_tokens(
    args: argparse.Namespace, since: Optional[datetime], until: datetime
) -> Optional[Dict[str, Any]]:
    """Read every token source the flags name and sum them (None when no flag was given)."""
    if not wants_tokens(args):
        return None
    if getattr(args, "copilot_window", False) and since is None:
        raise UsageError("--copilot-window needs a start time (`outcome finish`, or `outcome tokens --since`)")
    try:
        for value in args.thread:
            token_usage._ref(value, "T3 thread id")
        for value in args.claude_agent:
            token_usage._ref(value, "Claude agent id")
        for value in args.codex_session:
            token_usage._ref(value, "Codex session id or agent nickname")
        for value in args.copilot_session:
            token_usage._ref(value, "Copilot session id")
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    t3_home = resolve_t3_home(args.t3_home)
    copilot = token_usage.copilot_home(resolve_user_path(args.copilot_home) if args.copilot_home else None)
    usages: List[Dict[str, Any]] = []
    for thread_id in args.thread:
        usage = token_usage.t3_thread_usage(t3_home, thread_id, since)
        instance = usage.get("providerInstance") or ""
        if usage["status"] == "unavailable" and "copilot" in instance.lower() and usage.get("span"):
            # T3 gets no counts from Copilot over ACP; Copilot's own store has them.
            span_from = outcomes.parse_time(usage["span"]["from"])
            span_to = outcomes.parse_time(usage["span"]["to"]) or until
            fallback = token_usage.copilot_usage(copilot, since=span_from, until=span_to)
            fallback["ref"] = thread_id
            usage = fallback
        usages.append(usage)
    claude = token_usage.claude_home(str(resolve_user_path(args.claude_home)) if args.claude_home else None)
    for agent_id in args.claude_agent:
        usages.append(token_usage.claude_agent_usage(claude, agent_id))
    codex = token_usage.codex_home(str(resolve_user_path(args.codex_home)) if args.codex_home else None)
    for ref in args.codex_session:
        usages.append(token_usage.codex_session_usage(codex, ref, since))
    for session_id in args.copilot_session:
        usages.append(token_usage.copilot_usage(copilot, session_id=session_id))
    if getattr(args, "copilot_window", False):
        usages.append(token_usage.copilot_usage(copilot, since=since, until=until))
    return token_usage.combine(usages)


def run_outcome(args: argparse.Namespace, profile: Dict[str, Any], profile_path: Path, today: date) -> int:
    outcomes_dir, source = resolve_outcomes_dir(args.outcomes_dir, profile)
    pending_dir = route_state_dir() / "pending"
    command = args.outcome_command
    if command in ("finish", "cancel") and not outcomes.ID_PATTERN.match(args.id):
        raise UsageError(f"not an outcome id: {args.id!r} (use the id `outcome start` printed)")

    if command == "dir":
        if args.path is not None:
            profile["outcomesDir"] = None if args.path == CLEAR else str(resolve_user_path(args.path).resolve())
            save_profile(profile_path, profile, today)
            outcomes_dir, source = resolve_outcomes_dir(args.outcomes_dir, profile)
            if source in ("flag", "env") and profile["outcomesDir"]:
                print(f"warning: {source} overrides the saved directory", file=sys.stderr)
        records, warnings = outcomes.read_records(outcomes_dir)
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        payload = {"dir": str(outcomes_dir), "source": source, "records": len(records),
                   "machine": outcomes.machine_id(route_state_dir())}
        emit_change(args, f"Outcome directory: {outcomes_dir} ({source}); {len(records)} records; "
                          f"this machine writes {payload['machine']}.jsonl", payload)
        return 0

    if command == "start":
        now = resolve_now(args)
        usage, error = fetch_usage_snapshot(args)
        provider = usage_provider(usage, args.provider)
        text = outcome_text_args(args)
        entry = {
            "id": outcomes.new_id(),
            "startedAt": now.isoformat(timespec="seconds"),
            "provider": args.provider,
            "model": args.model,
            "effort": text["effort"],
            "taskClass": text["task_class"],
            "task": text["task"],
            "live": bool(provider and provider.get("refreshed") is True),
            "windows": outcomes.snapshot_windows(provider),
            "snapshotError": error or (provider or {}).get("refreshError"),
        }
        outcomes.save_pending(pending_dir, entry)
        note = "" if entry["live"] else " (quota not read live; spend will not be measured)"
        emit_change(args, f"{entry['id']}{note}",
                    {"id": entry["id"], "startedAt": entry["startedAt"], "liveQuota": entry["live"],
                     "windows": [w["id"] for w in entry["windows"]], "snapshotError": entry["snapshotError"]})
        return 0

    if command == "cancel":
        removed = outcomes.remove_pending(pending_dir, args.id)
        emit_change(args, f"{'Cancelled' if removed else 'No pending outcome'} {args.id}",
                    {"cancelled": removed, "id": args.id})
        return 0

    if command == "pending":
        entries = outcomes.list_pending(pending_dir)
        view = [{k: e.get(k) for k in ("id", "startedAt", "provider", "model", "effort", "taskClass", "task")}
                for e in entries]
        if args.format == "json":
            print(json.dumps({"pending": view}, ensure_ascii=False, indent=2))
        elif not view:
            print("No pending outcomes.")
        else:
            for e in view:
                print(f"- {e['id']} {e['startedAt']} {e['provider']}/{e['model']} {e.get('task') or ''}".rstrip())
        return 0

    machine = outcomes.machine_id(route_state_dir())
    plan = (profile["providers"].get(getattr(args, "provider", "") or "") or {}).get("plan")

    if command == "finish":
        entry = outcomes.load_pending(pending_dir, args.id)
        if entry is None:
            raise UsageError(f"no pending outcome {args.id!r} on this machine; see `t3-tools route outcome pending`")
        now = resolve_now(args)
        provider_id, model = str(entry.get("provider")), str(entry.get("model"))
        usage, error = fetch_usage_snapshot(args)
        provider = usage_provider(usage, provider_id)
        live = bool(provider and provider.get("refreshed") is True)
        note = None
        spend: List[Dict[str, Any]] = []
        if not entry.get("live"):
            note = "start_not_live"
        elif not live:
            note = "finish_not_live"
        else:
            windows = model_quota_windows(provider, provider_id, model, profile, now)
            spend = outcomes.spend_between(entry.get("windows") or [], outcomes.snapshot_windows(provider), windows)
            if not spend:
                note = "no_matching_windows"
        started = outcomes.parse_time(entry.get("startedAt"))
        existing, _ = outcomes.read_records(outcomes_dir)
        others = [e for e in outcomes.list_pending(pending_dir)
                  if e.get("id") != args.id and e.get("provider") == provider_id]
        concurrent = len(others) + outcomes.overlapping(
            [r for r in existing if r["machine"] == machine], provider_id, started, now)
        record = outcomes.build_record(
            machine=machine, provider=provider_id, model=model, rating=args.rating, now=now,
            effort=entry.get("effort"), task_class=entry.get("taskClass"),
            task=entry.get("task"), verdict=args.verdict,
            notes=outcomes.clean_text(args.notes, outcomes.NOTES_MAX_CHARS),
            plan=(profile["providers"].get(provider_id) or {}).get("plan"),
            started_at=entry.get("startedAt"), spend=spend, spend_measured=note is None,
            spend_note=note, concurrent=concurrent, outcome_id=args.id,
            tokens=collect_tokens(args, started, now),
        )
        path = outcomes.append_record(outcomes_dir, machine, record)
        outcomes.remove_pending(pending_dir, args.id)
        emit_change(args, describe_record(record), {"recorded": True, "path": str(path), "record": record})
        return 0

    if command == "add":
        now = resolve_now(args)
        spend = parse_spent_arg(args.spent) if args.spent else []
        text = outcome_text_args(args)
        record = outcomes.build_record(
            machine=machine, provider=args.provider, model=args.model, rating=args.rating, now=now,
            effort=text["effort"], task_class=text["task_class"], task=text["task"], verdict=args.verdict,
            notes=outcomes.clean_text(args.notes, outcomes.NOTES_MAX_CHARS), plan=plan,
            spend=spend, spend_measured=bool(spend), spend_note=None if spend else "not_reported",
            tokens=collect_tokens(args, None, now),
        )
        path = outcomes.append_record(outcomes_dir, machine, record)
        emit_change(args, describe_record(record), {"recorded": True, "path": str(path), "record": record})
        return 0

    if command == "tokens":
        if not wants_tokens(args):
            raise UsageError("name at least one source: --thread, --claude-agent, --codex-session, "
                             "--copilot-session, or --copilot-window")
        since = None
        if args.since:
            since = parse_iso(args.since)
            if since is None:
                raise UsageError(f"--since must be an ISO 8601 timestamp: {args.since!r}")
        combined = collect_tokens(args, since, resolve_now(args))
        if args.format == "json":
            print(json.dumps({"tokens": combined}, ensure_ascii=False, indent=2))
        else:
            print(token_usage.format_tokens(combined))
            for item in combined["sources"]:
                print(f"- {item['source']} {item['ref']}: {item['status']}"
                      f"{' (' + item['note'] + ')' if item['note'] else ''}")
        return 0

    if command in ("list", "stats"):
        records, warnings = outcomes.read_records(outcomes_dir)
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        since = None
        if args.days is not None:
            if args.days <= 0:
                raise UsageError("--days must be positive")
            since = resolve_now(args) - timedelta(days=args.days)
        selected = outcomes.filter_records(records, provider=args.provider, model=args.model,
                                           task_class=args.task_class, since=since)
        if command == "list":
            if args.limit < 0:
                raise UsageError("--limit must be 0 or more")
            newest = list(reversed(selected))[: args.limit or None]
            if args.format == "json":
                print(json.dumps({"dir": str(outcomes_dir), "total": len(selected), "records": newest},
                                 ensure_ascii=False, indent=2))
            else:
                print(render_outcome_list(newest), end="")
            return 0
        groups = outcomes.summarize(selected)
        if args.format == "json":
            print(json.dumps({"dir": str(outcomes_dir), "records": len(selected), "groups": groups},
                             ensure_ascii=False, indent=2))
        elif not groups:
            print("No outcomes recorded.")
        else:
            print("\n".join(render_outcome_table(groups)))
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
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
