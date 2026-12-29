"""Unit tests for t3_usage."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from t3_usage import cli


def make_provider_cache(
    *,
    instance_id: str = "codex",
    display_name: str = "Codex",
    enabled: bool = True,
    checked_at: str = "2026-12-22T01:00:00Z",
    used_percent: float = 25.0,
    resets_at: str = "2026-12-22T06:00:00Z",
) -> dict:
    return {
        "instanceId": instance_id,
        "driver": instance_id,
        "displayName": display_name,
        "enabled": enabled,
        "installed": True,
        "status": "ready",
        "auth": {
            "email": "secret-user@example.com",
            "accessToken": "super-secret-token",
            "refreshToken": "super-secret-refresh",
            "workspaceId": "ws-private-12345",
        },
        "usageLimits": {
            "checkedAt": checked_at,
            "windows": [
                {
                    "id": "5h",
                    "kind": "rolling",
                    "label": "5h",
                    "usedPercent": used_percent,
                    "resetsAt": resets_at,
                    "windowDurationMins": 300,
                }
            ],
            "resetCredits": {
                "availableCount": 2,
                "nextExpiresAt": "2026-12-31T15:00:00Z",
            },
        },
    }


class TestUsageTool(unittest.TestCase):
    def test_privacy_whitelist_strips_sensitive_fields(self) -> None:
        raw = make_provider_cache()
        now = datetime(2026, 12, 22, 10, 30, tzinfo=cli.KST)
        rec = cli.sanitize_provider_record(raw, "codex", now, 90.0, {})
        self.assertIsNotNone(rec)
        serialized = json.dumps(rec, ensure_ascii=False)
        for forbidden in ("secret-user@example.com", "super-secret-token", "super-secret-refresh", "ws-private-12345", '"auth"'):
            self.assertNotIn(forbidden, serialized)
        assert rec is not None
        self.assertEqual(rec["ageMinutes"], 30.0)
        self.assertFalse(rec["stale"])
        self.assertEqual(rec["windows"][0]["remainingPercent"], 75.0)
        self.assertEqual(rec["resetCredits"]["availableCount"], 2)

    def test_collect_from_cache_ignores_non_provider_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t3_home = Path(tmp) / ".t3"
            caches = t3_home / "caches"
            caches.mkdir(parents=True)
            (caches / "codex.json").write_text(json.dumps(make_provider_cache()), encoding="utf-8")
            (caches / "claudeAgent.json").write_text(
                json.dumps(make_provider_cache(instance_id="claudeAgent", display_name="Claude", enabled=False)),
                encoding="utf-8",
            )
            (caches / "codex-local-probe.json").write_text(
                json.dumps(make_provider_cache(instance_id="probe")),
                encoding="utf-8",
            )
            (caches / "acp-temp.json").write_text(
                json.dumps(make_provider_cache(instance_id="acp")),
                encoding="utf-8",
            )

            now = datetime(2026, 12, 22, 10, 30, tzinfo=cli.KST)
            providers, err = cli.collect_from_cache(t3_home, now, 90.0, {}, include_disabled=False)
            self.assertIsNone(err)
            self.assertEqual([p["id"] for p in providers], ["codex"])

            providers_all, err = cli.collect_from_cache(t3_home, now, 90.0, {}, include_disabled=True)
            self.assertIsNone(err)
            self.assertEqual([p["id"] for p in providers_all], ["claudeAgent", "codex"])

    def test_refreshable_providers_without_cached_quota_are_kept_for_live_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t3_home = Path(tmp) / ".t3"
            caches = t3_home / "caches"
            caches.mkdir(parents=True)
            claude = make_provider_cache(instance_id="claudeAgent", display_name="Claude")
            del claude["usageLimits"]  # T3 rewrote the cache before its next usage poll
            (caches / "claudeAgent.json").write_text(json.dumps(claude), encoding="utf-8")
            (caches / "codex.json").write_text('{"instanceId": "codex", "usageLim', encoding="utf-8")  # mid-write
            cursor = make_provider_cache(instance_id="cursor", display_name="Cursor")
            del cursor["usageLimits"]
            (caches / "cursor.json").write_text(json.dumps(cursor), encoding="utf-8")

            now = datetime(2026, 12, 22, 10, 30, tzinfo=cli.KST)
            with mock.patch.object(cli, "CACHE_READ_RETRY_SECONDS", 0):
                providers, err = cli.collect_from_cache(t3_home, now, 90.0, {}, include_disabled=False)
            self.assertIsNone(err)
            by_id = {p["id"]: p for p in providers}
            self.assertEqual(sorted(by_id), ["claudeAgent", "codex"])  # cursor has no live reader
            self.assertEqual((by_id["claudeAgent"]["label"], by_id["claudeAgent"]["windows"],
                              by_id["claudeAgent"]["stale"], by_id["claudeAgent"]["unavailableReason"]),
                             ("Claude", [], True, "no_cached_usage"))
            self.assertEqual(by_id["codex"]["unavailableReason"], "cache_unreadable")
            self.assertNotIn("secret", json.dumps(providers))

            # A file rewritten between the two reads is picked up by the retry.
            reads = iter(['{"broken', json.dumps(make_provider_cache())])
            with mock.patch.object(cli, "CACHE_READ_RETRY_SECONDS", 0), \
                    mock.patch.object(Path, "read_text", lambda self, encoding=None: next(reads)):
                self.assertEqual(cli.read_cache_json(caches / "codex.json")["instanceId"], "codex")

    def test_default_target_date_kst_0900_cutoff(self) -> None:
        before_cutoff = datetime(2026, 12, 22, 8, 59, tzinfo=cli.KST)
        at_cutoff = datetime(2026, 12, 22, 9, 0, tzinfo=cli.KST)
        self.assertEqual(cli.default_target_date(before_cutoff), date(2026, 12, 21))
        self.assertEqual(cli.default_target_date(at_cutoff), date(2026, 12, 22))

    def test_diary_and_day_window_bounds(self) -> None:
        target = date(2026, 12, 22)
        d_start, d_end = cli.diary_window_bounds(target, "diary")
        self.assertEqual(d_start, datetime(2026, 12, 22, 6, 0, tzinfo=cli.KST))
        self.assertEqual(d_end, datetime(2026, 12, 23, 6, 0, tzinfo=cli.KST))

        day_start, day_end = cli.diary_window_bounds(target, "day")
        self.assertEqual(day_start, datetime(2026, 12, 22, 0, 0, tzinfo=cli.KST))
        self.assertEqual(day_end, datetime(2026, 12, 23, 0, 0, tzinfo=cli.KST))

    def test_summary_deduplicates_stale_checked_at_and_tracks_resets(self) -> None:
        target = date(2026, 12, 22)
        start, end = cli.diary_window_bounds(target, "diary")
        snapshots = [
            {
                "recordedAt": "2026-12-22T09:00:00+09:00",
                "source": "cache",
                "providers": [
                    {
                        "id": "codex",
                        "label": "Codex",
                        "checkedAt": "2026-12-22T08:50:00+09:00",
                        "ageMinutes": 10.0,
                        "stale": False,
                        "windows": [
                            {"id": "5h", "label": "5h", "usedPercent": 20.0, "remainingPercent": 80.0, "resetsAt": "2026-12-22T12:00:00+09:00"}
                        ],
                    }
                ],
            },
            # Repeated stale snapshot with identical checkedAt must not add consumption or refresh count.
            {
                "recordedAt": "2026-12-22T11:00:00+09:00",
                "source": "cache",
                "providers": [
                    {
                        "id": "codex",
                        "label": "Codex",
                        "checkedAt": "2026-12-22T08:50:00+09:00",
                        "ageMinutes": 130.0,
                        "stale": True,
                        "windows": [
                            {"id": "5h", "label": "5h", "usedPercent": 20.0, "remainingPercent": 80.0, "resetsAt": "2026-12-22T12:00:00+09:00"}
                        ],
                    }
                ],
            },
            # Fresh update: used 20 -> 55 (+35%)
            {
                "recordedAt": "2026-12-22T11:30:00+09:00",
                "source": "cache",
                "providers": [
                    {
                        "id": "codex",
                        "label": "Codex",
                        "checkedAt": "2026-12-22T11:25:00+09:00",
                        "ageMinutes": 5.0,
                        "stale": False,
                        "windows": [
                            {"id": "5h", "label": "5h", "usedPercent": 55.0, "remainingPercent": 45.0, "resetsAt": "2026-12-22T12:00:00+09:00"}
                        ],
                    }
                ],
            },
            # Window reset: resetsAt changed and used is 15 (+15%, total 50%, 1 reset)
            {
                "recordedAt": "2026-12-22T13:00:00+09:00",
                "source": "cache",
                "providers": [
                    {
                        "id": "codex",
                        "label": "Codex",
                        "checkedAt": "2026-12-22T12:55:00+09:00",
                        "ageMinutes": 5.0,
                        "stale": False,
                        "windows": [
                            {"id": "5h", "label": "5h", "usedPercent": 15.0, "remainingPercent": 85.0, "resetsAt": "2026-12-22T17:00:00+09:00"}
                        ],
                    }
                ],
            },
        ]
        summary = cli.summarize_snapshots(snapshots, target, "diary", start, end)
        self.assertEqual(summary["snapshotCount"], 4)
        self.assertEqual(summary["staleSnapshotCount"], 1)
        win = summary["windows"][0]
        self.assertEqual(win["startRemainingPercent"], 80.0)
        self.assertEqual(win["minRemainingPercent"], 45.0)
        self.assertEqual(win["endRemainingPercent"], 85.0)
        self.assertEqual(win["estimatedConsumedPercent"], 50.0)
        self.assertEqual(win["resetCount"], 1)
        self.assertEqual(win["refreshCount"], 3)

        md = cli.render_summary_markdown(summary, include_hourly=True)
        self.assertIn("시간대별 잔여량", md)
        self.assertIn("80%*", md)
        self.assertIn("50% (리셋 1회)", md)

    def test_cli_flags_work_before_and_after_subcommand_and_respect_caller_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            caller_dir = Path(tmp) / "other-workspace"
            caller_dir.mkdir()
            t3_home = caller_dir / "fake-t3"
            (t3_home / "caches").mkdir(parents=True)
            (t3_home / "caches" / "codex.json").write_text(
                json.dumps(make_provider_cache(checked_at="2026-12-22T01:00:00Z")),
                encoding="utf-8",
            )
            env = {
                "T3_TOOLS_CALLER_CWD": str(caller_dir),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # Flags AFTER subcommand (matching `mise run t3-tools:usage:record -- ...`)
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            "record",
                            "--source",
                            "cache",
                            "--t3-home",
                            "fake-t3",
                            "--log-dir",
                            "rel-logs",
                            "--format",
                            "json",
                        ]
                    )
                self.assertEqual(rc, 0)
                payload = json.loads(out.getvalue())
                self.assertTrue(payload["recorded"])
                recorded_path = Path(payload["path"])
                self.assertTrue(recorded_path.is_file())
                self.assertTrue(str(recorded_path).startswith(str(caller_dir / "rel-logs")))

                # Flags BEFORE subcommand also work
                out2 = io.StringIO()
                with redirect_stdout(out2):
                    rc2 = cli.main(
                        [
                            "--log-dir",
                            "rel-logs",
                            "summary",
                            "--window",
                            "day",
                            "--date",
                            datetime.now(cli.KST).date().isoformat(),
                            "--format",
                            "json",
                        ]
                    )
                self.assertEqual(rc2, 0)
                summ = json.loads(out2.getvalue())
                self.assertEqual(summ["snapshotCount"], 1)

    def test_log_dir_resolution_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            explicit = base / "explicit"
            usage_dir = base / "usage-dir"
            legacy_dir = base / "legacy-dir"
            state_root = base / "state-root"

            with mock.patch.dict(
                os.environ,
                {
                    "T3_TOOLS_STATE_DIR": str(state_root),
                    "AGENT_DIARY_USAGE_DIR": str(legacy_dir),
                    "T3_TOOLS_USAGE_LOG_DIR": str(usage_dir),
                },
                clear=False,
            ):
                self.assertEqual(cli.resolve_log_dir(str(explicit)), explicit)
                self.assertEqual(cli.resolve_log_dir(None), usage_dir)

            with mock.patch.dict(
                os.environ,
                {"T3_TOOLS_STATE_DIR": str(state_root), "AGENT_DIARY_USAGE_DIR": str(legacy_dir)},
                clear=False,
            ):
                os.environ.pop("T3_TOOLS_USAGE_LOG_DIR", None)
                self.assertEqual(cli.resolve_log_dir(None), legacy_dir)

            with mock.patch.dict(os.environ, {"T3_TOOLS_STATE_DIR": str(state_root)}, clear=False):
                os.environ.pop("T3_TOOLS_USAGE_LOG_DIR", None)
                os.environ.pop("AGENT_DIARY_USAGE_DIR", None)
                self.assertEqual(cli.resolve_log_dir(None), state_root / "usage")

    def test_skip_if_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t3_home = Path(tmp) / ".t3"
            log_dir = Path(tmp) / "logs"
            (t3_home / "caches").mkdir(parents=True)
            (t3_home / "caches" / "codex.json").write_text(
                json.dumps(make_provider_cache(checked_at="2026-12-22T01:00:00Z")),
                encoding="utf-8",
            )
            out1 = io.StringIO()
            with redirect_stdout(out1):
                rc1 = cli.main(["record", "--source", "cache", "--t3-home", str(t3_home), "--log-dir", str(log_dir)])
            self.assertEqual(rc1, 0)

            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = cli.main(
                    [
                        "record",
                        "--source",
                        "cache",
                        "--t3-home",
                        str(t3_home),
                        "--log-dir",
                        str(log_dir),
                        "--skip-if-unchanged",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc2, 0)
            payload = json.loads(out2.getvalue())
            self.assertFalse(payload["recorded"])
            self.assertTrue(payload["skipped"])

    def test_default_state_root_macos_linux_and_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            custom_xdg = base / "xdg-state"
            win_local = base / "localappdata"
            host_path_cls = type(base)

            with mock.patch.object(cli, "Path", host_path_cls), mock.patch.object(
                host_path_cls, "home", return_value=fake_home
            ):
                # macOS default (no XDG_STATE_HOME)
                with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                    cli.os, "name", "posix"
                ), mock.patch.object(cli.sys, "platform", "darwin"):
                    self.assertEqual(
                        cli.default_state_root(),
                        fake_home / "Library" / "Application Support" / "t3-tools",
                    )

                # macOS respects absolute XDG_STATE_HOME
                with mock.patch.dict(
                    os.environ, {"XDG_STATE_HOME": str(custom_xdg)}, clear=True
                ), mock.patch.object(cli.os, "name", "posix"), mock.patch.object(
                    cli.sys, "platform", "darwin"
                ):
                    self.assertEqual(cli.default_state_root(), custom_xdg / "t3-tools")

                # Linux default (no XDG_STATE_HOME)
                with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                    cli.os, "name", "posix"
                ), mock.patch.object(cli.sys, "platform", "linux"):
                    self.assertEqual(
                        cli.default_state_root(),
                        fake_home / ".local" / "state" / "t3-tools",
                    )

                # Relative XDG_STATE_HOME is ignored per XDG spec
                with mock.patch.dict(
                    os.environ, {"XDG_STATE_HOME": "relative/state"}, clear=True
                ), mock.patch.object(cli.os, "name", "posix"), mock.patch.object(
                    cli.sys, "platform", "linux"
                ):
                    self.assertEqual(
                        cli.default_state_root(),
                        fake_home / ".local" / "state" / "t3-tools",
                    )

                # Windows LOCALAPPDATA
                with mock.patch.dict(
                    os.environ, {"LOCALAPPDATA": str(win_local)}, clear=True
                ), mock.patch.object(cli.os, "name", "nt"):
                    self.assertEqual(cli.default_state_root(), win_local / "t3-tools")

    @unittest.skipIf(os.name == "nt", "POSIX executable permission test")
    def test_resolve_t3_executable_posix_fallbacks_and_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            t3_home = base / "t3home"
            t3_bin = t3_home / "bin" / "t3"
            t3_bin.parent.mkdir(parents=True)
            t3_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            t3_bin.chmod(0o755)

            caller_dir = base / "caller"
            rel_bin = caller_dir / "custom-t3"
            caller_dir.mkdir(parents=True)
            rel_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            rel_bin.chmod(0o755)

            # Minimal PATH without t3: falls back to t3_home/bin/t3
            with mock.patch.dict(
                os.environ,
                {"PATH": "/nonexistent", "T3_TOOLS_CALLER_CWD": str(caller_dir)},
                clear=True,
            ):
                self.assertEqual(cli.resolve_t3_executable("t3", t3_home), str(t3_bin))
                # Explicit unknown command name does NOT silently fall back to t3_home/bin/t3
                self.assertIsNone(cli.resolve_t3_executable("nonexistent-cli", t3_home))
                # Explicit relative path resolves against T3_TOOLS_CALLER_CWD
                self.assertEqual(cli.resolve_t3_executable("./custom-t3", t3_home), str(rel_bin))

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_append_snapshot_refuses_symlinked_parent_or_dangling_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            log_dir = base / "logs"
            outside = base / "outside"
            log_dir.mkdir()
            outside.mkdir()

            # Symlinked year directory
            (log_dir / "2026").symlink_to(outside)
            snap = {"recordedAt": "2026-12-25T12:00:00+09:00", "providers": []}
            with self.assertRaises(ValueError):
                cli.append_snapshot(log_dir, snap)

            # Dangling symlink at target file path
            (log_dir / "2026").unlink()
            target_dir = log_dir / "2026" / "12"
            target_dir.mkdir(parents=True)
            (target_dir / "2026-12-25.jsonl").symlink_to(outside / "dangling.jsonl")
            with self.assertRaises(ValueError):
                cli.append_snapshot(log_dir, snap)


if __name__ == "__main__":
    unittest.main()
