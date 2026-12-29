"""Unit tests for t3_route."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from t3_route import cli, confirm, outcomes, tokens

NOW = "2026-12-25T12:00:00+09:00"


def usage_snapshot() -> dict:
    return {
        "schemaVersion": 1,
        "recordedAt": NOW,
        "source": "cache",
        "providers": [
            {
                "id": "claudeAgent",
                "driver": "claudeAgent",
                "label": "Claude",
                "enabled": True,
                "status": "ready",
                "checkedAt": NOW,
                "ageMinutes": 1.0,
                "stale": False,
                "windows": [
                    {
                        "id": "five_hour",
                        "kind": "session",
                        "label": "Session",
                        "usedPercent": 95.0,
                        "remainingPercent": 5.0,
                        "resetsAt": "2026-12-25T14:00:00+09:00",
                        "windowDurationMins": 300,
                    },
                    {
                        # 84 of 168 hours elapsed -> elapsed 50%, used 40% -> slack +10
                        "id": "seven_day",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 40.0,
                        "remainingPercent": 60.0,
                        "resetsAt": "2026-12-29T00:00:00+09:00",
                        "windowDurationMins": 10080,
                    },
                ],
            },
            {
                "id": "codex",
                "driver": "codex",
                "label": "Codex",
                "enabled": True,
                "status": "ready",
                "checkedAt": "2026-12-25T08:00:00+09:00",
                "ageMinutes": 240.0,
                "stale": True,
                "windows": [
                    {
                        "id": "secondary",
                        "kind": "weekly",
                        "label": "Weekly",
                        "usedPercent": 0.0,
                        "remainingPercent": 100.0,
                        "resetsAt": None,
                        "windowDurationMins": 10080,
                    }
                ],
            },
        ],
    }


def provider_cache(instance_id: str, label: str, *, enabled: bool = True, models: list = None) -> dict:
    return {
        "instanceId": instance_id,
        "driver": instance_id,
        "displayName": label,
        "enabled": enabled,
        "status": "ready",
        "auth": {"email": "secret-user@example.com", "accessToken": "super-secret-token"},
        "skills": [{"name": "s", "path": "C:/private/skill"}],
        "models": models
        if models is not None
        else [
            {
                "slug": f"{instance_id}-big",
                "name": "Big Model",
                "isDefault": True,
                "aliases": ["big"],
                "capabilities": {
                    "optionDescriptors": [
                        {
                            "id": "effort",
                            "type": "select",
                            "description": "secret-ish description",
                            "options": [{"id": "low", "label": "Low"}, {"id": "high", "label": "High"}],
                            "currentValue": "low",
                        }
                    ]
                },
            },
            {"slug": f"{instance_id}-small", "name": "Small Model"},
        ],
    }


class RouteTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.t3_home = self.root / "t3"
        caches = self.t3_home / "caches"
        caches.mkdir(parents=True)
        for name, payload in {
            "claudeAgent.json": provider_cache("claudeAgent", "Claude"),
            "codex.json": provider_cache("codex", "Codex"),
            "cursor.json": provider_cache("cursor", "Cursor", enabled=False, models=[]),
            "acpRegistry_local_general.json": provider_cache("acpRegistry_local_general", "Local"),
            "acp-model-options-abc.json": {"binding": "x", "models": {}},
            "codex-local-probe.json": {"executablePath": "C:/secret/codex.exe"},
        }.items():
            (caches / name).write_text(json.dumps(payload), encoding="utf-8")
        self.usage_path = self.root / "usage.json"
        self.usage_path.write_text(json.dumps(usage_snapshot()), encoding="utf-8")
        self.profile_path = self.root / "state" / "route" / "profile.json"
        env = {k: v for k, v in os.environ.items()
               if k not in ("T3_TOOLS_ROUTE_PROFILE", "T3_TOOLS_CALLER_CWD", "T3_TOOLS_ROUTE_OUTCOMES_DIR")}
        env["T3_TOOLS_STATE_DIR"] = str(self.root / "state")
        self.env_patch = mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:  # argparse errors
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def common(self) -> list:
        return ["--profile", str(self.profile_path), "--t3-home", str(self.t3_home)]

    def inputs_json(self, *extra: str) -> dict:
        code, out, err = self.run_cli(
            "inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW, "--format", "json", *extra
        )
        self.assertEqual(code, 0, err)
        return json.loads(out)


class InputsTests(RouteTestCase):
    def test_merges_quota_models_and_flags_unknown_plans(self) -> None:
        report = self.inputs_json()
        ids = [p["id"] for p in report["providers"]]
        # metered providers first, disabled cursor excluded
        self.assertEqual(ids, ["claudeAgent", "codex", "acpRegistry_local_general"])
        needs = {n["provider"]: n["priority"] for n in report["needsUserInput"]}
        self.assertEqual(
            needs, {"claudeAgent": "required", "codex": "required", "acpRegistry_local_general": "optional"}
        )
        self.assertIn("route plan set claudeAgent", report["needsUserInput"][0]["recordWith"])
        self.assertFalse(report["profile"]["exists"])

    def test_pace_and_floor_computation(self) -> None:
        claude = self.inputs_json()["providers"][0]
        windows = {w["id"]: w for w in claude["quota"]["windows"]}
        self.assertEqual(windows["seven_day"]["elapsedPercent"], 50.0)
        self.assertEqual(windows["seven_day"]["paceSlackPercent"], 10.0)
        self.assertTrue(windows["five_hour"]["nearLimit"])
        self.assertFalse(windows["seven_day"]["nearLimit"])
        self.assertEqual(claude["quota"]["nearLimitWindows"], ["five_hour"])
        self.assertEqual(claude["quota"]["minLongWindowPaceSlackPercent"], 10.0)

    def test_just_started_window_has_no_pace(self) -> None:
        # Antigravity-style pools: Gemini is mid-week and under pace; the third-party
        # pool started 10 minutes ago with 1.5% used, which is noise, not "over pace".
        snapshot = usage_snapshot()
        snapshot["providers"].append({
            "id": "antigravity", "driver": "antigravity", "label": "Antigravity", "enabled": True,
            "status": "ready", "checkedAt": NOW, "ageMinutes": 0.5, "stale": False,
            "windows": [
                {   # 84 of 168 hours elapsed -> elapsed 50%, used 10% -> slack +40
                    "id": "gemini-weekly", "kind": "weekly", "label": "Gemini Models · Weekly",
                    "usedPercent": 10.0, "remainingPercent": 90.0,
                    "resetsAt": "2026-12-29T00:00:00+09:00", "windowDurationMins": 10080,
                },
                {   # 10 minutes into the week -> elapsed 0.1%
                    "id": "3p-weekly", "kind": "weekly", "label": "Claude and GPT models · Weekly",
                    "usedPercent": 1.5, "remainingPercent": 98.5,
                    "resetsAt": "2027-01-01T11:50:00+09:00", "windowDurationMins": 10080,
                },
            ],
        })
        self.usage_path.write_text(json.dumps(snapshot), encoding="utf-8")
        quota = next(p for p in self.inputs_json()["providers"] if p["id"] == "antigravity")["quota"]
        windows = {w["id"]: w for w in quota["windows"]}
        self.assertTrue(windows["3p-weekly"]["earlyWindow"])
        self.assertIsNone(windows["3p-weekly"]["paceSlackPercent"])
        self.assertEqual(windows["3p-weekly"]["elapsedPercent"], 0.1)
        self.assertEqual(windows["gemini-weekly"]["paceSlackPercent"], 40.0)
        pools = {p["name"]: p for p in quota["pools"]}
        self.assertEqual(pools["Gemini Models"]["minLongWindowPaceSlackPercent"], 40.0)
        self.assertIsNone(pools["Claude and GPT models"]["minLongWindowPaceSlackPercent"])
        self.assertTrue(pools["Claude and GPT models"]["paceJustStarted"])

        code, out, err = self.run_cli("inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW)
        self.assertEqual(code, 0, err)
        row = next(line for line in out.splitlines() if line.startswith("| Antigravity · Claude and GPT models"))
        self.assertIn("| just started |", row)
        self.assertIn("pace slack just started", out)

        # Heavy use right after the reset is a real signal, not noise: report it.
        snapshot["providers"][-1]["windows"][1].update(usedPercent=50.0, remainingPercent=50.0)
        self.usage_path.write_text(json.dumps(snapshot), encoding="utf-8")
        quota = next(p for p in self.inputs_json()["providers"] if p["id"] == "antigravity")["quota"]
        heavy = next(w for w in quota["windows"] if w["id"] == "3p-weekly")
        self.assertFalse(heavy["earlyWindow"])
        self.assertEqual(heavy["paceSlackPercent"], -49.9)

    def test_not_started_window_and_stale_warning(self) -> None:
        report = self.inputs_json()
        codex = report["providers"][1]
        window = codex["quota"]["windows"][0]
        self.assertTrue(window["notStarted"])
        self.assertEqual(window["paceSlackPercent"], 100.0)
        self.assertTrue(any("Codex: quota data is stale" in w for w in report["warnings"]))

    def test_models_summary_full_none(self) -> None:
        summary = self.inputs_json()["providers"][0]["models"]
        self.assertEqual(summary[0], {
            "id": "claudeAgent-big", "name": "Big Model", "isDefault": True,
            "effort": "effort: low|high", "confirm": None, "rating": None,
            "quotaWindows": ["five_hour", "seven_day"],
        })
        full = self.inputs_json("--models", "full")["providers"][0]["models"][0]
        self.assertEqual(full["options"][0], {"id": "effort", "values": ["low", "high"], "type": "select", "default": "low"})
        self.assertEqual(full["aliases"], ["big"])
        self.assertEqual(self.inputs_json("--models", "none")["providers"][0]["models"], [])

    def test_never_leaks_sensitive_fields(self) -> None:
        for detail in ("summary", "full"):
            code, out, err = self.run_cli(
                "inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW,
                "--format", "json", "--models", detail,
            )
            self.assertEqual(code, 0, err)
            for needle in ("secret-user@example.com", "super-secret-token", "C:/private", "C:/secret", "description"):
                self.assertNotIn(needle, out)

    def test_quota_failure_still_reports_plans(self) -> None:
        code, out, err = self.run_cli(
            "inputs", *self.common(), "--usage-json", str(self.root / "missing.json"), "--format", "json"
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["quotaSource"]["error"], "usage_json_unreadable")
        self.assertTrue(any("quota unavailable" in w for w in report["warnings"]))
        self.assertTrue(all(p["quota"] is None for p in report["providers"]))

    def test_markdown_output(self) -> None:
        code, out, err = self.run_cli("inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW)
        self.assertEqual(code, 0, err)
        self.assertIn("| Claude (`claudeAgent`) | **unknown** |", out)
        self.assertIn("## Needs user input", out)

    def test_global_flags_before_subcommand(self) -> None:
        code, out, err = self.run_cli(
            *self.common(), "inputs", "--usage-json", str(self.usage_path), "--now", NOW, "--format", "json"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["profile"]["path"], str(self.profile_path))


class ProfileTests(RouteTestCase):
    def test_plan_set_roundtrip_and_clear(self) -> None:
        code, _, err = self.run_cli(
            "plan", "set", "claudeAgent", *self.common(), "--plan", "Max 20x", "--price", "$200/mo",
            "--capacity-weight", "4",
        )
        self.assertEqual(code, 0, err)
        saved = json.loads(self.profile_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["claudeAgent"], {"plan": "Max 20x", "price": "$200/mo", "capacityWeight": 4.0})
        self.assertIsNotNone(saved["reviewedAt"])

        report = self.inputs_json()
        claude = report["providers"][0]
        self.assertTrue(claude["planKnown"])
        self.assertEqual(claude["plan"]["plan"], "Max 20x")
        self.assertNotIn("claudeAgent", [n["provider"] for n in report["needsUserInput"]])

        code, _, err = self.run_cli("plan", "set", "claudeAgent", *self.common(), "--price", "-")
        self.assertEqual(code, 0, err)
        saved = json.loads(self.profile_path.read_text(encoding="utf-8"))
        self.assertNotIn("price", saved["providers"]["claudeAgent"])

        code, _, _ = self.run_cli("plan", "unset", "claudeAgent", *self.common())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.profile_path.read_text(encoding="utf-8"))["providers"], {})

    def test_plan_set_unknown_provider_warns(self) -> None:
        code, _, err = self.run_cli("plan", "set", "nope", *self.common(), "--plan", "x")
        self.assertEqual(code, 0)
        self.assertIn("not a provider", err)

    def test_invalid_arguments_exit_2(self) -> None:
        self.assertEqual(self.run_cli("plan", "set", "codex", *self.common())[0], 2)
        self.assertEqual(self.run_cli("plan", "set", "codex", *self.common(), "--capacity-weight", "-3")[0], 2)
        self.assertEqual(self.run_cli("model", "set", "codex", "m", *self.common(), "--tier", "9")[0], 2)
        self.assertEqual(self.run_cli("bogus")[0], 2)
        self.assertFalse(self.profile_path.exists())

    def test_model_ratings_optional_and_attached(self) -> None:
        code, _, err = self.run_cli(
            "model", "set", "claudeAgent", "claudeAgent-big", *self.common(), "--tier", "5", "--windows", "five_hour, seven_day"
        )
        self.assertEqual(code, 0, err)
        models = {m["id"]: m for m in self.inputs_json()["providers"][0]["models"]}
        self.assertEqual(models["claudeAgent-big"]["rating"], {"tier": 5, "quotaWindows": ["five_hour", "seven_day"]})
        self.assertIsNone(models["claudeAgent-small"]["rating"])
        # rating without a plan does not make the plan known
        self.assertIn("claudeAgent", [n["provider"] for n in self.inputs_json()["needsUserInput"]])

        code, _, _ = self.run_cli("model", "unset", "claudeAgent", "claudeAgent-big", *self.common())
        self.assertEqual(code, 0)
        self.assertNotIn("claudeAgent", json.loads(self.profile_path.read_text(encoding="utf-8"))["providers"])

    def test_tolerates_undefined_and_invalid_fields(self) -> None:
        self.profile_path.parent.mkdir(parents=True)
        self.profile_path.write_text(json.dumps({
            "reviewedAt": "2026-01-01",
            "providers": {
                "claudeAgent": {"plan": "Pro", "capacityWeight": "lots", "models": {"x": {"tier": 7, "cost": None}}},
                "codex": {},
                "ghost": {"plan": "Old"},
            },
        }), encoding="utf-8")
        report = self.inputs_json()
        claude = report["providers"][0]
        self.assertEqual(claude["plan"], {"plan": "Pro", "price": None, "capacityWeight": None, "notes": None})
        joined = "\n".join(report["warnings"])
        self.assertIn("capacityWeight must be a positive number", joined)
        self.assertIn("tier must be an integer 1-5", joined)
        self.assertIn("last reviewed", joined)
        self.assertIn("'ghost' is not a known", joined)
        self.assertIn("codex", [n["provider"] for n in report["needsUserInput"]])

    def test_invalid_json_profile_is_runtime_error(self) -> None:
        self.profile_path.parent.mkdir(parents=True)
        self.profile_path.write_text("{not json", encoding="utf-8")
        code, _, err = self.run_cli("plan", "show", *self.common())
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", err)

    def test_refuses_symlinked_profile(self) -> None:
        target = self.root / "elsewhere.json"
        target.write_text("{}", encoding="utf-8")
        self.profile_path.parent.mkdir(parents=True)
        try:
            os.symlink(target, self.profile_path)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        self.assertEqual(self.run_cli("plan", "show", *self.common())[0], 1)
        self.assertEqual(self.run_cli("plan", "set", "codex", *self.common(), "--plan", "x")[0], 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")

    def test_plan_show_json(self) -> None:
        self.run_cli("plan", "set", "codex", *self.common(), "--plan", "Pro")
        code, out, _ = self.run_cli("plan", "show", *self.common(), "--format", "json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["exists"])
        self.assertEqual(data["providers"]["codex"]["plan"], "Pro")


class SetupTests(RouteTestCase):
    def test_setup_requires_tty(self) -> None:
        with mock.patch.object(cli, "is_interactive", return_value=False):
            code, _, err = self.run_cli("setup", *self.common(), "--usage-json", str(self.usage_path))
        self.assertEqual(code, 2)
        self.assertIn("route plan set", err)

    def test_setup_flow_saves_plans_and_skips_optional_fields(self) -> None:
        answers = iter([
            "Max 5x", "", "",   # Claude: plan, skip price, skip weight
            "Plus", "$20/mo", "1",  # Codex
            "local", "", "",    # Local
            "y",                # rate models?
            "y", "4", "",       # rate Claude models: big tier 4, skip cost
            "", "",             # small: skip both
            "n",                # skip Codex models
            "n",                # skip Local models
            "",                 # save (default yes)
        ])
        with mock.patch.object(cli, "is_interactive", return_value=True), \
                mock.patch("builtins.input", lambda _prompt="": next(answers)):
            code, out, err = self.run_cli("setup", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW)
        self.assertEqual(code, 0, err)
        self.assertIn("Saved", out)
        saved = json.loads(self.profile_path.read_text(encoding="utf-8"))["providers"]
        self.assertEqual(saved["claudeAgent"], {"plan": "Max 5x", "models": {"claudeAgent-big": {"tier": 4}}})
        self.assertEqual(saved["codex"], {"plan": "Plus", "price": "$20/mo", "capacityWeight": 1.0})
        self.assertEqual(saved["acpRegistry_local_general"], {"plan": "local"})

    def test_setup_abort_saves_nothing(self) -> None:
        def eof(_prompt=""):
            raise EOFError

        with mock.patch.object(cli, "is_interactive", return_value=True), mock.patch("builtins.input", eof):
            code, _, err = self.run_cli("setup", *self.common(), "--usage-json", str(self.usage_path))
        self.assertEqual(code, 1)
        self.assertIn("nothing saved", err)
        self.assertFalse(self.profile_path.exists())


class CrossPlatformTests(RouteTestCase):
    def test_default_state_root_macos_linux_and_windows(self) -> None:
        base = self.root
        fake_home = base / "home"
        custom_xdg = base / "xdg-state"
        win_local = base / "localappdata"
        caller_dir = base / "caller"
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

            # macOS ignores relative XDG_STATE_HOME per XDG spec
            with mock.patch.dict(
                os.environ, {"XDG_STATE_HOME": "relative/state"}, clear=True
            ), mock.patch.object(cli.os, "name", "posix"), mock.patch.object(
                cli.sys, "platform", "darwin"
            ):
                self.assertEqual(
                    cli.default_state_root(),
                    fake_home / "Library" / "Application Support" / "t3-tools",
                )

            # Linux default (no XDG_STATE_HOME)
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                cli.os, "name", "posix"
            ), mock.patch.object(cli.sys, "platform", "linux"):
                self.assertEqual(
                    cli.default_state_root(),
                    fake_home / ".local" / "state" / "t3-tools",
                )

            # Linux ignores relative XDG_STATE_HOME per XDG spec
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

            # T3_TOOLS_STATE_DIR override resolves relative paths against T3_TOOLS_CALLER_CWD
            with mock.patch.dict(
                os.environ,
                {"T3_TOOLS_STATE_DIR": "rel-state", "T3_TOOLS_CALLER_CWD": str(caller_dir)},
                clear=True,
            ):
                self.assertEqual(cli.default_state_root(), caller_dir / "rel-state")

    def test_relative_paths_resolve_against_caller_cwd(self) -> None:
        caller_dir = self.root
        with mock.patch.dict(os.environ, {"T3_TOOLS_CALLER_CWD": str(caller_dir)}, clear=False):
            code, _, err = self.run_cli(
                "plan", "set", "codex", "--profile", "rel/profile.json", "--t3-home", "t3", "--plan", "Plus"
            )
            self.assertEqual(code, 0, err)
            rel_profile = caller_dir / "rel" / "profile.json"
            self.assertTrue(rel_profile.is_file())

            code, out, err = self.run_cli(
                "inputs", "--profile", "rel/profile.json", "--t3-home", "t3",
                "--usage-json", "usage.json", "--now", NOW, "--format", "json",
            )
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertEqual(report["profile"]["path"], str(rel_profile))
            codex = next(p for p in report["providers"] if p["id"] == "codex")
            self.assertEqual(codex["plan"]["plan"], "Plus")

    def test_global_flags_between_nested_subcommands(self) -> None:
        code, _, err = self.run_cli(
            "plan", "--profile", str(self.profile_path), "--t3-home", str(self.t3_home),
            "set", "codex", "--plan", "Pro",
        )
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli(
            "plan", "--profile", str(self.profile_path), "show", "--format", "json"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["providers"]["codex"]["plan"], "Pro")

        code, _, err = self.run_cli(
            "model", "--profile", str(self.profile_path), "set", "codex", "codex-big", "--tier", "5"
        )
        self.assertEqual(code, 0, err)
        saved = json.loads(self.profile_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["codex"]["models"]["codex-big"]["tier"], 5)

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_symlink_handling_for_profile_ancestors_and_caches(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()

        # Dangling symlink at profile target
        dangling_profile = self.root / "dangling-profile.json"
        dangling_profile.symlink_to(outside / "missing.json")
        self.assertEqual(self.run_cli("plan", "show", "--profile", str(dangling_profile))[0], 1)
        self.assertEqual(self.run_cli("plan", "set", "codex", "--profile", str(dangling_profile), "--plan", "x")[0], 1)

        # Symlinked ancestor directory when intermediate directory does not exist yet
        linked_state = self.root / "linked-state"
        linked_state.symlink_to(outside)
        nested_profile = linked_state / "route" / "profile.json"
        self.assertEqual(self.run_cli("plan", "set", "codex", "--profile", str(nested_profile), "--plan", "x")[0], 1)
        self.assertFalse((outside / "route").exists())

        # Dangling symlink for caches directory is reported as symlink refused (not missing)
        bad_t3_home = self.root / "bad-t3"
        bad_t3_home.mkdir()
        (bad_t3_home / "caches").symlink_to(outside / "nonexistent-caches")
        catalog, cat_err = cli.collect_model_catalog(bad_t3_home)
        self.assertEqual(catalog, {})
        self.assertEqual(cat_err, "cache_dir_symlink_refused")

        # On macOS, /tmp is a symlink to /private/tmp; profiles directly under /tmp must be allowed
        if cli.sys.platform == "darwin" and Path("/tmp").is_symlink():
            self.assertFalse(cli.is_symlinked(Path("/tmp/nonexistent-t3-route-test.json")))
            self.assertFalse(cli.is_symlinked(Path("/tmp/nonexistent-t3-route-dir/profile.json")))

    def test_separate_pools_and_scoped_windows_are_not_merged(self) -> None:
        def window(window_id: str, label: str, used: float) -> dict:
            return {"id": window_id, "label": label, "kind": "weekly", "usedPercent": used,
                    "windowDurationMins": 10080, "resetsAt": "2026-12-27T00:00:00+09:00"}

        now = cli.parse_iso("2026-12-25T00:00:00+09:00")
        quota = cli.summarize_quota({"windows": [
            window("gemini-weekly", "Gemini Models · Weekly", 5),
            window("3p-weekly", "Claude and GPT models · Weekly", 90),
        ]}, now)
        self.assertIsNone(quota["minRemainingPercent"])
        self.assertEqual([p["minRemainingPercent"] for p in quota["pools"]], [95.0, 10.0])
        for model_id, pool in (("gemini-x", "Gemini Models"), ("claude-x", "Claude and GPT models"),
                               ("mystery", None)):
            model = {"id": model_id, "rating": None}
            cli.assign_quota_windows(model, quota)
            self.assertEqual(model.get("quotaPool"), pool)
        rated = {"id": "gemini-x", "rating": {"quotaWindows": ["3p-weekly"]}}
        cli.assign_quota_windows(rated, quota)
        self.assertEqual(rated["quotaWindows"], ["3p-weekly"])

        claude = cli.summarize_quota({"windows": [
            window("seven_day", "Weekly", 40), window("seven_day_fable", "Weekly · Fable", 99),
        ]}, now)
        self.assertNotIn("pools", claude)
        self.assertEqual(claude["minRemainingPercent"], 60.0)
        for model_id, ids in (("claude-opus-x", ["seven_day"]),
                              ("claude-fable-x", ["seven_day", "seven_day_fable"])):
            model = {"id": model_id, "rating": None}
            cli.assign_quota_windows(model, claude)
            self.assertEqual(model["quotaWindows"], ids)

    def test_refresh_is_on_by_default(self) -> None:
        parse = cli.build_parser().parse_args
        self.assertEqual(parse(["inputs"]).refresh, "all")
        self.assertEqual(parse(["inputs", "--refresh", "stale"]).refresh, "stale")
        self.assertIsNone(parse(["inputs", "--no-refresh"]).refresh)

    def test_inputs_invokes_usage_subprocess_with_resolved_t3_home(self) -> None:
        # Add usageLimits to claudeAgent.json so sibling t3_usage cache mode returns windows
        claude_cache = self.t3_home / "caches" / "claudeAgent.json"
        payload = json.loads(claude_cache.read_text(encoding="utf-8"))
        payload["usageLimits"] = {
            "checkedAt": "2026-12-25T03:00:00Z",
            "windows": [
                {
                    "id": "seven_day",
                    "kind": "weekly",
                    "label": "Weekly",
                    "usedPercent": 25.0,
                    "resetsAt": "2026-12-28T15:00:00Z",
                    "windowDurationMins": 10080,
                }
            ],
        }
        claude_cache.write_text(json.dumps(payload), encoding="utf-8")

        with mock.patch.dict(os.environ, {"T3_TOOLS_CALLER_CWD": str(self.root)}, clear=False):
            code, out, err = self.run_cli(
                "inputs", "--no-refresh", "--profile", "state/route/profile.json", "--t3-home", "t3",
                "--source", "cache", "--now", NOW, "--format", "json",
            )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertIsNone(report["quotaSource"]["error"])
        self.assertEqual(report["quotaSource"]["source"], "cache")
        claude = next(p for p in report["providers"] if p["id"] == "claudeAgent")
        self.assertTrue(claude["subscriptionMetered"])
        self.assertEqual(claude["quota"]["minRemainingPercent"], 75.0)


class OutcomeTests(RouteTestCase):
    START = "2026-12-25T12:00:00+09:00"
    END = "2026-12-25T12:30:00+09:00"

    def write_usage(self, five_hour: float, seven_day: float, *, live: bool = True,
                    seven_day_reset: str = "2026-12-29T00:00:00+09:00") -> None:
        snapshot = usage_snapshot()
        claude = snapshot["providers"][0]
        claude["windows"][0]["usedPercent"] = five_hour
        claude["windows"][1]["usedPercent"] = seven_day
        claude["windows"][1]["resetsAt"] = seven_day_reset
        if live:
            claude["refreshed"] = True
        self.usage_path.write_text(json.dumps(snapshot), encoding="utf-8")

    def outcome(self, *argv: str):
        return self.run_cli("outcome", *argv, *self.common())

    def start(self, *extra: str, now: str = START) -> str:
        code, out, err = self.outcome("start", "claudeAgent", "claude-sonnet-5-5", "--usage-json",
                                      str(self.usage_path), "--now", now, "--format", "json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)["id"]

    def finish(self, outcome_id: str, *extra: str, now: str = END) -> dict:
        code, out, err = self.outcome("finish", outcome_id, "--usage-json", str(self.usage_path),
                                      "--now", now, "--format", "json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)["record"]

    def outcome_files(self) -> list:
        return sorted((self.root / "state" / "route" / "outcomes").glob("*.jsonl"))

    def test_start_finish_measures_spend_on_the_model_windows(self) -> None:
        self.write_usage(90.0, 40.0)
        outcome_id = self.start("--effort", "medium", "--task-class", "standard",
                                "--task", "Write tests\nfor the parser")
        self.write_usage(92.5, 43.0)
        record = self.finish(outcome_id, "--rating", "4", "--verdict", "adequate", "--notes", "needed one fix")
        self.assertEqual(record["id"], outcome_id)
        self.assertTrue(record["spendMeasured"])
        self.assertEqual({s["window"]: s["deltaPercent"] for s in record["spend"]},
                         {"five_hour": 2.5, "seven_day": 3.0})
        self.assertEqual(record["durationMinutes"], 30.0)
        self.assertEqual(record["task"], "Write tests for the parser")
        self.assertEqual((record["effort"], record["taskClass"], record["rating"], record["verdict"]),
                         ("medium", "standard", 4, "adequate"))
        self.assertEqual(record["concurrent"], 0)
        files = self.outcome_files()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stem, record["machine"])
        code, out, _ = self.outcome("pending", "--format", "json")
        self.assertEqual(json.loads(out)["pending"], [])
        # finishing twice is an argument error
        code, _, err = self.outcome("finish", outcome_id, "--rating", "4", "--usage-json", str(self.usage_path))
        self.assertEqual(code, 2)
        self.assertIn("no pending outcome", err)

    def test_spend_not_measured_without_live_quota_or_across_a_reset(self) -> None:
        self.write_usage(10.0, 40.0, live=False)
        outcome_id = self.start()
        self.write_usage(12.0, 41.0)
        record = self.finish(outcome_id, "--rating", "3")
        self.assertFalse(record["spendMeasured"])
        self.assertEqual(record["spendNote"], "start_not_live")
        self.assertEqual(record["spend"], [])

        self.write_usage(10.0, 90.0)
        outcome_id = self.start()
        self.write_usage(12.0, 2.0, seven_day_reset="2027-01-05T00:00:00+09:00")
        record = self.finish(outcome_id, "--rating", "5")
        by_window = {s["window"]: s for s in record["spend"]}
        self.assertIsNone(by_window["seven_day"]["deltaPercent"])
        self.assertTrue(by_window["seven_day"]["reset"])
        self.assertEqual(by_window["five_hour"]["deltaPercent"], 2.0)

    def test_concurrent_delegations_on_the_same_provider_are_counted(self) -> None:
        self.write_usage(10.0, 40.0)
        first = self.start()
        self.start(now="2026-12-25T12:05:00+09:00")
        record = self.finish(first, "--rating", "4")
        self.assertEqual(record["concurrent"], 1)
        code, out, _ = self.outcome("pending", "--format", "json")
        self.assertEqual(len(json.loads(out)["pending"]), 1)
        pending_id = json.loads(out)["pending"][0]["id"]
        code, out, _ = self.outcome("cancel", pending_id, "--format", "json")
        self.assertTrue(json.loads(out)["cancelled"])

    def test_records_from_every_machine_are_merged_and_summarized(self) -> None:
        code, _, err = self.outcome("add", "codex", "gpt-big", "--rating", "2", "--verdict", "too-weak",
                                    "--task-class", "hard", "--effort", "high", "--spent", "secondary=6",
                                    "--now", self.START)
        self.assertEqual(code, 0, err)
        other = self.root / "state" / "route" / "outcomes" / "0123456789abcdef.jsonl"
        foreign = {
            "schemaVersion": 1, "id": "feedfacefeedface", "recordedAt": self.END, "machine": "0123456789abcdef",
            "provider": "codex", "model": "gpt-big", "taskClass": "hard", "rating": 4, "verdict": "adequate",
            "spend": [{"window": "secondary", "label": "Weekly", "deltaPercent": 4}], "spendMeasured": True,
            "email": "someone@example.com", "task": "x" * 500,
        }
        other.write_text("\n".join([json.dumps(foreign), json.dumps(foreign), "{not json", ""]), encoding="utf-8")

        code, out, err = self.outcome("stats", "--format", "json")
        self.assertEqual(code, 0)
        self.assertIn("skipped 1 unreadable", err)
        groups = json.loads(out)["groups"]
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual((group["runs"], group["avgRating"]), (2, 3.0))
        self.assertEqual(group["verdicts"], {"adequate": 1, "too-weak": 1})
        self.assertEqual(group["medianSpend"][0]["medianPercent"], 5.0)

        code, out, _ = self.outcome("list", "--format", "json", "--task-class", "hard")
        records = json.loads(out)["records"]
        self.assertEqual([r["rating"] for r in records], [4, 2])  # newest first
        self.assertNotIn("email", json.dumps(records))
        self.assertLessEqual(len(records[0]["task"]), outcomes.TASK_MAX_CHARS)
        code, out, _ = self.outcome("list", "--format", "json", "--task-class", "mechanical")
        self.assertEqual(json.loads(out)["records"], [])

        report = self.inputs_json()
        self.assertEqual(report["outcomes"]["records"], 2)
        self.assertEqual(report["outcomes"]["groups"][0]["model"], "gpt-big")
        code, out, _ = self.run_cli("inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW)
        self.assertIn("## Past outcomes (2 records", out)
        self.assertIn("too-weak 1", out)

    def test_outcome_dir_is_saved_in_the_profile_and_env_overrides_it(self) -> None:
        synced = self.root / "synced"
        code, out, err = self.outcome("dir", str(synced), "--format", "json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["source"], "profile")
        self.assertEqual(json.loads(self.profile_path.read_text(encoding="utf-8"))["outcomesDir"],
                         str(synced.resolve()))
        self.outcome("add", "codex", "m", "--rating", "3")
        self.assertEqual(len(list(synced.glob("*.jsonl"))), 1)
        with mock.patch.dict(os.environ, {"T3_TOOLS_ROUTE_OUTCOMES_DIR": str(self.root / "env-dir")}):
            code, out, _ = self.outcome("dir", "--format", "json")
            self.assertEqual(json.loads(out)["source"], "env")
        code, out, _ = self.outcome("dir", "-", "--format", "json")
        self.assertEqual(json.loads(out)["source"], "default")

    def test_invalid_outcome_arguments_exit_2(self) -> None:
        self.assertEqual(self.outcome("add", "codex", "m", "--rating", "6")[0], 2)
        self.assertEqual(self.outcome("add", "codex", "m")[0], 2)
        self.assertEqual(self.outcome("add", "codex", "m", "--rating", "3", "--spent", "weekly")[0], 2)
        self.assertEqual(self.outcome("finish", "not-an-id", "--rating", "3")[0], 2)
        self.assertEqual(self.outcome("add", "codex", "m", "--rating", "3", "--verdict", "great")[0], 2)

    def test_symlinked_outcome_log_is_refused(self) -> None:
        outcome_dir = self.root / "state" / "route" / "outcomes"
        outcome_dir.mkdir(parents=True)
        target = self.root / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        machine = outcomes.machine_id(self.root / "state" / "route")
        try:
            (outcome_dir / f"{machine}.jsonl").symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        code, _, err = self.outcome("add", "codex", "m", "--rating", "3")
        self.assertEqual(code, 1)
        self.assertIn("symlink", err)


class TokenTests(RouteTestCase):
    """Token counts read from T3 turns, Claude/Codex subagent logs, and Copilot's store."""

    THREAD = "thread:delegated-task:command%3Amcp%3Aabc"
    START, END = OutcomeTests.START, OutcomeTests.END
    write_usage, outcome = OutcomeTests.write_usage, OutcomeTests.outcome
    start, finish = OutcomeTests.start, OutcomeTests.finish

    def setUp(self) -> None:
        super().setUp()
        self.claude_home = self.root / "claude"
        self.codex_home = self.root / "codex"
        self.copilot_home = self.root / "copilot"

    def homes(self) -> list:
        return ["--claude-home", str(self.claude_home), "--codex-home", str(self.codex_home),
                "--copilot-home", str(self.copilot_home)]

    def write_t3_turns(self, turns: list) -> None:
        """turns: (thread_id, instance, started_at, completed_at, turnTokenUsage or None)."""
        (self.t3_home / "userdata").mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.t3_home / "userdata" / "statev2.sqlite"))
        try:
            conn.execute("create table orchestration_v2_projection_provider_turns (provider_turn_id text, "
                         "thread_id text, run_attempt_id text, started_at text, completed_at text, payload_json text)")
            conn.execute("create table orchestration_v2_projection_run_attempts (attempt_id text, "
                         "provider_instance_id text, payload_json text)")
            for n, (thread_id, instance, started, completed, usage) in enumerate(turns):
                conn.execute("insert into orchestration_v2_projection_run_attempts values (?, ?, ?)",
                             (f"attempt-{n}", instance, json.dumps({"secret": "attempt payload"})))
                payload = {"model": "fallback-model", "prompt": "do not read", "turnTokenUsage": usage}
                conn.execute("insert into orchestration_v2_projection_provider_turns values (?, ?, ?, ?, ?, ?)",
                             (f"turn-{n}", thread_id, f"attempt-{n}", started, completed, json.dumps(payload)))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def turn_usage(inp: int, cached: int, written: int, out: int, *, status: str = "complete", **extra) -> dict:
        return {"usageScope": "main_agent", "usageStatus": status, "inputTokens": inp, "cachedInputTokens": cached,
                "cacheCreationTokens": written, "outputTokens": out, "reasoningTokens": 10,
                "models": ["claude-sonnet-5-5"], "hasSubagents": False, **extra}

    def write_copilot(self, rows: list) -> None:
        self.copilot_home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.copilot_home / "session-store.db"))
        try:
            conn.execute("create table assistant_usage_events (session_id text, model text, initiator text, "
                         "input_tokens int, output_tokens int, cache_read_tokens int, cache_write_tokens int, "
                         "reasoning_tokens int, total_nano_aiu int, request_multiplier real, created_at text)")
            conn.execute("create table turns (session_id text, user_message text)")
            conn.execute("insert into turns values ('s1', 'private prompt text')")
            conn.executemany("insert into assistant_usage_events values (?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

    def tokens_json(self, *argv: str) -> dict:
        code, out, err = self.outcome("tokens", *argv, *self.homes(), "--format", "json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["tokens"]

    def test_finish_reads_t3_turns_started_after_the_outcome_start(self) -> None:
        self.write_t3_turns([
            (self.THREAD, "claudeAgent", "2026-12-25T02:00:00Z", "2026-12-25T02:10:00Z",
             self.turn_usage(9999, 0, 0, 9999)),  # before start: an earlier task in a reused thread
            (self.THREAD, "claudeAgent", "2026-12-25T03:01:00Z", "2026-12-25T03:10:00Z",
             self.turn_usage(1000, 700, 200, 50, otherUsage={"inputTokens": 30, "outputTokens": 2})),
            (self.THREAD, "claudeAgent", "2026-12-25T03:11:00Z", "2026-12-25T03:20:00Z",
             self.turn_usage(2000, 1500, 100, 80)),
            ("other-thread", "claudeAgent", "2026-12-25T03:05:00Z", "2026-12-25T03:06:00Z",
             self.turn_usage(5, 0, 0, 5)),
        ])
        self.write_usage(10.0, 40.0)
        outcome_id = self.start()
        record = self.finish(outcome_id, "--rating", "4", "--thread", self.THREAD, *self.homes())
        t = record["tokens"]
        self.assertEqual(t["status"], "complete")
        self.assertEqual((t["inputTokens"], t["cachedInputTokens"], t["cacheWriteTokens"], t["outputTokens"]),
                         (3000, 2200, 300, 130))
        self.assertEqual((t["calls"], t["sideInputTokens"], t["sideOutputTokens"]), (2, 30, 2))
        self.assertEqual(t["models"], ["claude-sonnet-5-5"])
        self.assertEqual(tokens.fresh_input(t), 500)
        self.assertNotIn("do not read", json.dumps(record))

        code, out, _ = self.outcome("stats", "--format", "json")
        median = json.loads(out)["groups"][0]["medianTokens"]
        self.assertEqual((median["runs"], median["totalTokens"], median["freshInputTokens"], median["outputTokens"]),
                         (1, 3130, 500, 130))
        code, out, _ = self.outcome("stats")
        self.assertIn("3.13k total, 500 fresh, 130 out (n=1)", out)

    def test_partial_unavailable_and_remote_threads(self) -> None:
        self.write_t3_turns([
            ("t-partial", "codex", "2026-12-25T03:01:00Z", "2026-12-25T03:02:00Z", self.turn_usage(100, 0, 0, 10)),
            ("t-partial", "codex", "2026-12-25T03:03:00Z", None, None),
            ("t-local", "acpRegistry_local_general", "2026-12-25T03:01:00Z", "2026-12-25T03:02:00Z",
             {"usageStatus": "unavailable"}),
        ])
        partial = self.tokens_json("--thread", "t-partial")
        self.assertEqual((partial["status"], partial["inputTokens"]), ("partial", 100))
        self.assertIn("still running", partial["sources"][0]["note"])
        local = self.tokens_json("--thread", "t-local")
        self.assertEqual((local["status"], local["inputTokens"]), ("unavailable", None))
        remote = self.tokens_json("--thread", "made-on-another-machine")
        self.assertEqual(remote["sources"][0]["note"], "thread_not_on_this_machine")
        both = self.tokens_json("--thread", "t-partial", "--thread", "t-local")
        self.assertEqual((both["status"], both["inputTokens"]), ("partial", 100))

    def test_claude_subagent_transcript_counts_each_message_once(self) -> None:
        folder = self.claude_home / "projects" / "C--proj" / "session-1" / "subagents"
        folder.mkdir(parents=True)
        usage = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 40,
                 "output_tokens": 7, "output_tokens_details": {"thinking_tokens": 3}}
        lines = [
            {"type": "user", "message": {"role": "user", "content": "secret prompt"}, "cwd": "C:/private"},
            {"type": "assistant", "message": {"id": "m1", "model": "claude-haiku-5-5",
                                              "usage": {**usage, "output_tokens": 1}}},
            {"type": "assistant", "message": {"id": "m1", "model": "claude-haiku-5-5", "usage": usage}},
            {"type": "assistant", "message": {"id": "m2", "model": "claude-haiku-5-5", "usage": usage}},
        ]
        (folder / "agent-a1b2c3.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        code, _, err = self.outcome("add", "claudeAgent", "claude-haiku-5-5", "--rating", "5",
                                    "--claude-agent", "a1b2c3", *self.homes())
        self.assertEqual(code, 0, err)
        code, out, _ = self.outcome("list", "--format", "json")
        record = json.loads(out)["records"][0]
        t = record["tokens"]
        self.assertEqual((t["inputTokens"], t["cachedInputTokens"], t["cacheWriteTokens"], t["outputTokens"],
                          t["reasoningTokens"], t["calls"]), (284, 200, 80, 14, 6, 2))
        self.assertNotIn("secret prompt", out)
        self.assertNotIn("private", out)
        missing = self.tokens_json("--claude-agent", "ffff00")
        self.assertEqual(missing["sources"][0]["note"], "transcript_not_found")

    def test_codex_session_by_id_or_subagent_nickname_without_account_fields(self) -> None:
        folder = self.codex_home / "sessions" / "2026" / "12" / "25"
        folder.mkdir(parents=True)
        sid = "01a2-sub-0001"
        meta = {"type": "session_meta", "payload": {
            "id": sid, "timestamp": "2026-12-25T03:05:00Z", "thread_source": "subagent",
            "creator_account_id": "acct-SECRET", "creator_user_id": "user-SECRET", "cwd": "C:/private",
            "agent_nickname": "Tesla",
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": "01a2-parent"}}}}}
        events = [
            meta,
            {"type": "turn_context", "payload": {"model": "gpt-6-luna", "effort": "medium"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 20, "reasoning_output_tokens": 5}}}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 900, "cached_input_tokens": 700, "cache_write_input_tokens": 0,
                "output_tokens": 40, "reasoning_output_tokens": 12}}}},
        ]
        (folder / f"rollout-2026-12-25T12-05-00-{sid}.jsonl").write_text(
            "\n".join(json.dumps(x) for x in events), encoding="utf-8")
        by_id = self.tokens_json("--codex-session", sid)
        self.assertEqual((by_id["inputTokens"], by_id["cachedInputTokens"], by_id["outputTokens"],
                          by_id["reasoningTokens"], by_id["models"]), (900, 700, 40, 12, ["gpt-6-luna"]))
        by_name = self.tokens_json("--codex-session", "tesla", "--since", "2026-12-25T03:00:00Z")
        self.assertEqual(by_name["sources"][0]["ref"], sid)
        later = self.tokens_json("--codex-session", "Tesla", "--since", "2026-12-25T04:00:00Z")
        self.assertEqual(later["status"], "unavailable")
        self.assertNotIn("SECRET", json.dumps([by_id, by_name]))

    def test_copilot_session_window_and_thread_fallback(self) -> None:
        self.write_copilot([
            ("s1", "gpt-6-luna", "user", 1000, 20, 0, 990, 5, 400_000_000, 1.0, "2026-12-25T03:05:00Z"),
            ("s1", "gpt-6-luna", "agent", 1100, 30, 990, 100, 5, 300_000_000, 1.0, "2026-12-25T03:06:00Z"),
            ("s2", "claude-sonnet-5.5", "user", 50, 5, 0, 45, 0, 1_000_000_000, 1.0, "2026-12-25T05:00:00Z"),
        ])
        one = self.tokens_json("--copilot-session", "s1")
        self.assertEqual((one["status"], one["inputTokens"], one["calls"], one["aiu"], one["premiumRequests"]),
                         ("complete", 2100, 2, 0.7, 1.0))
        window = self.tokens_json("--copilot-window", "--since", "2026-12-25T03:00:00Z",
                                  "--now", "2026-12-25T04:00:00Z")
        self.assertEqual((window["status"], window["inputTokens"]), ("approximate", 2100))
        self.assertIn("1 session", window["sources"][0]["note"])
        self.write_t3_turns([("t-copilot", "acpRegistry_github_copilot", "2026-12-25T03:04:00Z",
                              "2026-12-25T03:07:00Z", {"usageStatus": "unavailable"})])
        via_thread = self.tokens_json("--thread", "t-copilot")
        self.assertEqual((via_thread["status"], via_thread["inputTokens"], via_thread["sources"][0]["source"]),
                         ("approximate", 2100, "copilot"))
        self.assertNotIn("private prompt", json.dumps(via_thread))

    def test_token_argument_errors_exit_2(self) -> None:
        self.assertEqual(self.outcome("tokens")[0], 2)
        self.assertEqual(self.outcome("tokens", "--thread", "bad id")[0], 2)
        self.assertEqual(self.outcome("tokens", "--copilot-window")[0], 2)
        self.assertEqual(self.outcome("tokens", "--thread", "x1", "--since", "yesterday")[0], 2)
        self.assertEqual(self.outcome("add", "codex", "m", "--rating", "3", "--copilot-window")[0], 2)

    def test_foreign_token_fields_are_whitelisted(self) -> None:
        raw = {"status": "complete", "inputTokens": 10, "outputTokens": -4, "cachedInputTokens": "lots",
               "models": ["ok-model", "bad model with spaces", 3], "token": "sk-SECRET",
               "sources": [{"source": "t3-thread", "ref": "t1", "status": "complete", "path": "C:/x"},
                           {"source": "elsewhere", "ref": "t2", "status": "complete"}]}
        clean = tokens.normalize_tokens(raw)
        self.assertEqual((clean["inputTokens"], clean["outputTokens"], clean["cachedInputTokens"]), (10, 0, None))
        self.assertEqual(clean["models"], ["ok-model"])
        self.assertEqual(clean["sources"], [{"source": "t3-thread", "ref": "t1", "status": "complete", "note": None}])
        self.assertNotIn("SECRET", json.dumps(clean))
        self.assertIsNone(tokens.normalize_tokens({"status": "great"}))


class ConfirmTests(RouteTestCase):
    """Picks that need the user's confirmation: flagship always, high-tier at high effort."""

    def setUp(self) -> None:
        super().setUp()

        def model(slug: str, name: str, efforts: list, default: str = None) -> dict:
            option = {"id": "reasoningEffort", "options": [{"id": e} for e in efforts]}
            if default:
                option["currentValue"] = default
            return {"slug": slug, "name": name, "capabilities": {"optionDescriptors": [option]}}

        models = [
            model("gpt-6.3-astra", "GPT-6.3-Astra", ["low", "medium", "high", "xhigh"], "medium"),
            model("gpt-6.2-sol", "GPT-6.2-Sol", ["low", "medium", "high", "xhigh", "ultra"], "medium"),
            model("gpt-6-luna", "GPT-6-Luna", ["low", "medium", "high"], "high"),
            model("gemini-pro-orchestrator", "Orchestrator (Carbon)", []),
            model("console-model", "Console", ["high"], "high"),
        ]
        (self.t3_home / "caches" / "codex.json").write_text(
            json.dumps(provider_cache("codex", "Codex", models=models)), encoding="utf-8")
        claude = [model("claude-opus-5-5", "Claude Opus 5.5", ["low", "medium", "high", "max"]),
                  model("claude-fable-5-2", "Claude Fable 5.2", ["low", "high"], "low")]
        (self.t3_home / "caches" / "claudeAgent.json").write_text(
            json.dumps(provider_cache("claudeAgent", "Claude", models=claude)), encoding="utf-8")

    def check(self, provider: str, model: str, *extra: str) -> dict:
        code, out, err = self.run_cli("confirm", "check", provider, model, *extra, *self.common(), "--format", "json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_flagship_always_and_high_tier_at_high_effort(self) -> None:
        self.assertTrue(self.check("codex", "gpt-6.3-astra", "--effort", "low")["needsConfirmation"])
        self.assertTrue(self.check("claudeAgent", "claude-fable-5-2")["needsConfirmation"])
        carbon = self.check("codex", "gemini-pro-orchestrator")  # matched by display name
        self.assertEqual((carbon["needsConfirmation"], carbon["family"]), (True, "carbon"))
        for effort in ("high", "xhigh", "ultra"):
            self.assertTrue(self.check("codex", "gpt-6.2-sol", "--effort", effort)["needsConfirmation"], effort)
        self.assertFalse(self.check("codex", "gpt-6.2-sol", "--effort", "medium")["needsConfirmation"])
        self.assertFalse(self.check("codex", "gpt-6.2-sol")["needsConfirmation"])  # default medium
        unknown = self.check("claudeAgent", "claude-opus-5-5")  # no default effort in the catalog
        self.assertTrue(unknown["needsConfirmation"])
        self.assertIn("unknown", unknown["reason"])
        self.assertFalse(self.check("claudeAgent", "claude-opus-5-5", "--effort", "medium")["needsConfirmation"])
        # other models, and words that only contain a family name, never need it
        self.assertFalse(self.check("codex", "gpt-6-luna", "--effort", "xhigh")["needsConfirmation"])
        self.assertFalse(self.check("codex", "console-model", "--effort", "high")["needsConfirmation"])
        # a model missing from the catalog is still judged by its id
        self.assertTrue(self.check("antigravity", "gemini-4-neon", "--effort", "high")["needsConfirmation"])
        code, out, _ = self.run_cli("confirm", "check", "codex", "gpt-6.2-sol", "--effort", "high", *self.common())
        self.assertTrue(out.startswith("ask the user first"))

    def test_inputs_marks_models(self) -> None:
        report = self.inputs_json()
        models = {m["id"]: m for p in report["providers"] for m in p["models"]}
        self.assertEqual(models["gpt-6.3-astra"]["confirm"], "always")
        sol = models["gpt-6.2-sol"]
        self.assertEqual((sol["confirm"], sol["confirmEfforts"], sol["confirmAtDefaultEffort"], sol["defaultEffort"]),
                         ("high-effort", ["high", "xhigh", "ultra"], False, "medium"))
        self.assertTrue(models["claude-opus-5-5"]["confirmAtDefaultEffort"])
        self.assertIsNone(models["gpt-6-luna"]["confirm"])
        self.assertEqual(report["confirmation"]["policy"], confirm.default_policy())
        code, out, _ = self.run_cli("inputs", *self.common(), "--usage-json", str(self.usage_path), "--now", NOW)
        self.assertIn("`gpt-6.3-astra` ⚠", out)
        self.assertIn("`gpt-6.2-sol` ⚠high", out)
        self.assertIn("`claude-opus-5-5` ⚠high (default effort unknown)", out)

    def test_policy_set_show_and_reset(self) -> None:
        code, out, err = self.run_cli("confirm", "set", "--always", "Fable", "--high-effort", "none",
                                      "--efforts", "xhigh,max", *self.common(), "--format", "json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["policy"], {"always": ["fable"], "highEffort": [], "efforts": ["xhigh", "max"]})
        saved = json.loads(self.profile_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["confirmation"]["always"], ["fable"])
        self.assertFalse(self.check("codex", "gpt-6.3-astra")["needsConfirmation"])
        self.assertFalse(self.check("codex", "gpt-6.2-sol", "--effort", "xhigh")["needsConfirmation"])
        for key in ("--always", "--high-effort", "--efforts"):
            self.run_cli("confirm", "set", key, "-", *self.common())
        self.assertNotIn("confirmation", json.loads(self.profile_path.read_text(encoding="utf-8")))
        code, out, _ = self.run_cli("confirm", "show", *self.common())
        self.assertIn("Always ask: carbon, astra, fable", out)
        self.assertEqual(self.run_cli("confirm", "set", *self.common())[0], 2)
        self.assertEqual(self.run_cli("confirm", "set", "--always", "bad word!", *self.common())[0], 2)

    def test_invalid_policy_in_profile_falls_back_to_default(self) -> None:
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        self.profile_path.write_text(json.dumps({"schemaVersion": 1, "confirmation": {"always": "fable"}}),
                                     encoding="utf-8")
        code, out, err = self.run_cli("confirm", "show", *self.common(), "--format", "json")
        self.assertEqual(code, 0)
        self.assertIn("confirmation.always", err)
        self.assertEqual(json.loads(out)["policy"], confirm.default_policy())


if __name__ == "__main__":
    unittest.main()
