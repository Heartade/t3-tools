"""Unit tests for live quota refresh. No real CLI is started."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from t3_usage import cli, refresh

NOW = datetime(2026, 12, 25, 13, 0, tzinfo=cli.KST)

CLAUDE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 19% used · resets Dec 25 at 5pm (Asia/Seoul)
Current week (all models): 43% used · resets Dec 29 at 10am (Asia/Seoul)
Current week (Fable): 18% used

  41%  Check which model "implementer" subagents use
"""


def stale_provider(provider_id: str, stale: bool = True) -> dict:
    return {"id": provider_id, "label": provider_id, "stale": stale, "ageMinutes": 2000.0,
            "windows": [], "unavailableReason": "unsupported"}


class TestParsers(unittest.TestCase):
    def test_claude(self) -> None:
        windows = refresh.parse_claude_usage(CLAUDE_TEXT, NOW)
        self.assertEqual([w["id"] for w in windows], ["five_hour", "seven_day", "seven_day_fable"])
        self.assertEqual(windows[0]["usedPercent"], 19.0)
        reset = cli.parse_iso_timestamp(windows[1]["resetsAt"])
        if reset.utcoffset() is not None:
            self.assertEqual((reset.month, reset.day), (12, 29))
        self.assertIsNone(windows[2]["resetsAt"])

    def test_claude_reset_rolls_over_year_and_day(self) -> None:
        now = datetime(2026, 12, 31, 23, 0, tzinfo=cli.KST)
        self.assertTrue(refresh.parse_claude_reset("Jan 2 at 3:30am", now).startswith("2027-01-0"))
        self.assertIsNotNone(refresh.parse_claude_reset("2am", now))
        self.assertIsNone(refresh.parse_claude_reset("soon", now))

    def test_antigravity(self) -> None:
        payload = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75,
             "reset_time": "2026-12-29T06:06:44Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "2026-12-25T09:00:00Z"},
        ]}]}}}
        weekly, session = refresh.parse_antigravity_usage(payload)
        self.assertEqual((weekly["label"], weekly["usedPercent"]), ("Gemini Models · Weekly", 25.0))
        self.assertIsNone(session["resetsAt"])
        with self.assertRaises(refresh.RefreshError):
            refresh.parse_antigravity_usage({})

    def test_codex_keeps_only_limits(self) -> None:
        windows = refresh.parse_codex_limits({"accountId": "private-account", "rateLimits": {
            "primary": {"usedPercent": 13, "windowDurationMins": 300, "resetsAt": 1798175871},
            "secondary": {"usedPercent": 78, "windowDurationMins": 10080, "resetsAt": None},
        }})
        self.assertEqual([w["label"] for w in windows], ["Session", "Weekly"])
        self.assertNotIn("private-account", json.dumps(windows))


class TestRefreshProviders(unittest.TestCase):
    def run_refresh(self, providers: list, mode: str, query) -> None:
        with mock.patch.dict(refresh.QUERIES, {"codex": query}, clear=True):
            cli.refresh_providers(providers, mode, Path("unused"), NOW, 90.0)

    def test_replaces_stale_and_leaves_fresh_and_unknown(self) -> None:
        providers = [stale_provider("codex"), stale_provider("copilot")]
        self.run_refresh(providers, "stale", lambda home, now: [{"id": "primary", "usedPercent": 10}])
        self.assertFalse(providers[0]["stale"])
        self.assertTrue(providers[0]["refreshed"])
        self.assertNotIn("unavailableReason", providers[0])
        self.assertEqual(providers[0]["windows"][0]["remainingPercent"], 90.0)
        self.assertNotIn("refreshed", providers[1])

        fresh = [stale_provider("codex", stale=False)]
        self.run_refresh(fresh, "stale", lambda home, now: self.fail("queried a fresh provider"))
        self.run_refresh(fresh, "all", lambda home, now: [{"id": "primary", "usedPercent": 1}])
        self.assertTrue(fresh[0]["refreshed"])

    def test_failure_keeps_stale_data(self) -> None:
        def fail(home, now):
            raise refresh.RefreshError("cli_not_found")

        for query, error in ((fail, "cli_not_found"), (lambda home, now: [], "no_windows_reported")):
            providers = [stale_provider("codex")]
            self.run_refresh(providers, "stale", query)
            self.assertTrue(providers[0]["stale"])
            self.assertEqual(providers[0]["refreshError"], error)

    def test_finds_newest_t3_managed_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for version in ("0.9.0", "0.177.4"):
                binary = Path(tmp) / "tools" / "codex" / version / "bin" / "codex"
                binary.parent.mkdir(parents=True)
                binary.write_text("")
            with mock.patch.object(refresh.shutil, "which",
                                   side_effect=lambda p: p if tmp in p and Path(p).is_file() else None):
                self.assertIn("0.177.4", refresh.find_cli("codex", Path(tmp)))


if __name__ == "__main__":
    unittest.main()
