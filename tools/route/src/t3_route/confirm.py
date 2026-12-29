"""Which provider/model/effort picks need the user's confirmation before a delegation.

The policy lives in the routing profile (``confirmation``) and defaults to:

* ``always``: flagship families (Carbon, Astra, Fable) need confirmation at any effort.
* ``highEffort``: high-tier families (Neon, Sol, Opus) need it at an effort in ``efforts``.
* ``efforts``: high and above, by the names providers use for them.

A family matches a whole word in the model id or display name, case ignored, so
``sol`` matches ``gpt-6.2-sol`` but not ``console``, and ``carbon`` matches the
display name ``Orchestrator (Carbon)``. When the effort is not given, the model's
default effort counts; when that is unknown too, a high-effort family needs
confirmation.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

DEFAULT_POLICY: Dict[str, List[str]] = {
    "always": ["carbon", "astra", "fable"],
    "highEffort": ["neon", "sol", "opus"],
    "efforts": ["high", "xhigh", "max", "ultra", "ultrathink", "persistent"],
}
KEYS = tuple(DEFAULT_POLICY)
WORD = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")


def default_policy() -> Dict[str, List[str]]:
    return {key: list(values) for key, values in DEFAULT_POLICY.items()}


def clean_words(values: Any) -> Optional[List[str]]:
    if not isinstance(values, list):
        return None
    out: List[str] = []
    for value in values:
        word = value.strip().lower() if isinstance(value, str) else ""
        if not WORD.match(word):
            return None
        if word not in out:
            out.append(word)
    return out


def normalize_policy(raw: Any) -> Tuple[Dict[str, List[str]], List[str]]:
    """Profile ``confirmation`` -> full policy; missing keys take the default."""
    policy = default_policy()
    warnings: List[str] = []
    if raw is None:
        return policy, warnings
    if not isinstance(raw, dict):
        return policy, ["profile 'confirmation' is not an object; using the default policy"]
    for key in KEYS:
        if key not in raw:
            continue
        words = clean_words(raw[key])
        if words is None:
            warnings.append(f"profile confirmation.{key} must be a list of plain words; using the default")
        else:
            policy[key] = words
    return policy, warnings


def serialize_policy(policy: Dict[str, List[str]]) -> Optional[Dict[str, List[str]]]:
    """Only the keys that differ from the default (None when nothing does)."""
    out = {key: policy[key] for key in KEYS if policy.get(key) != DEFAULT_POLICY[key]}
    return out or None


def words_of(*texts: Optional[str]) -> set:
    found = set()
    for text in texts:
        if isinstance(text, str):
            found.update(w for w in re.split(r"[^a-z0-9]+", text.lower()) if w)
    return found


def model_rule(policy: Dict[str, List[str]], model_id: str, name: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """('always' | 'high-effort' | None, matched family)."""
    words = words_of(model_id, name)
    for family in policy["always"]:
        if family in words:
            return "always", family
    for family in policy["highEffort"]:
        if family in words:
            return "high-effort", family
    return None, None


def check(
    policy: Dict[str, List[str]],
    model_id: str,
    *,
    name: Optional[str] = None,
    effort: Optional[str] = None,
    default_effort: Optional[str] = None,
) -> Dict[str, Any]:
    rule, family = model_rule(policy, model_id, name)
    effective = effort or default_effort
    result: Dict[str, Any] = {
        "model": model_id,
        "effort": effort,
        "effectiveEffort": effective,
        "rule": rule,
        "family": family,
        "needsConfirmation": False,
        "reason": None,
    }
    if rule == "always":
        result["needsConfirmation"] = True
        result["reason"] = f"{family} is a flagship model: always ask first"
    elif rule == "high-effort":
        if effective is None:
            result["needsConfirmation"] = True
            result["reason"] = f"{family} is high-tier and the effort is unknown: ask first, or pick an effort below high"
        elif str(effective).lower() in policy["efforts"]:
            result["needsConfirmation"] = True
            source = "" if effort else " (the model's default)"
            result["reason"] = f"{family} is high-tier and effort {effective}{source} is high or above: ask first"
    return result


def triggering_efforts(policy: Dict[str, List[str]], values: Iterable[Any]) -> List[str]:
    return [str(v) for v in values if str(v).lower() in policy["efforts"]]
