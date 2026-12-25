"""Tests for the global mise config editing in scripts/install.sh."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def find_sh():
    """A POSIX sh: on PATH, or the one Git for Windows ships next to git.exe."""
    found = shutil.which("sh")
    if found or os.name != "nt":
        return found
    git = shutil.which("git")
    if not git:
        return None
    for parent in list(Path(git).resolve().parents)[:3]:
        for candidate in (parent / "usr" / "bin" / "sh.exe", parent / "bin" / "sh.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


# install.sh is POSIX-only, but Git for Windows ships `sh`, so it is tested there too.
SH = find_sh()
# Git's sh needs its own coreutils (dirname, grep, awk) when they are not on PATH.
SH_ENV = dict(os.environ)
if SH and not shutil.which("sh"):
    SH_ENV["PATH"] = str(Path(SH).parent) + os.pathsep + SH_ENV.get("PATH", "")


def posix(path: Path) -> str:
    return str(path).replace("\\", "/")


def script_root() -> str:
    """The repo root as install.sh sees it (`pwd -P`; `/c/...` under Git for Windows)."""
    proc = subprocess.run(
        [SH, "-c", 'cd "$1" && pwd -P', "sh", posix(ROOT)], capture_output=True, text=True, env=SH_ENV
    )
    return proc.stdout.strip() or posix(ROOT)


ENTRY = f"{script_root()}/tools/*/mise.tasks.toml" if SH else ""


@unittest.skipIf(SH is None, "POSIX sh not available")
class TestMiseGlobal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "config.toml"

    def install(self, text: str, *extra: str) -> "subprocess.CompletedProcess[str]":
        if text:
            self.config.write_text(text, encoding="utf-8")
        return self.run_script(*extra)

    def run_script(self, *extra: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            [SH, posix(ROOT / "scripts" / "install.sh"), "--mise-global", "--mise-config", posix(self.config), *extra],
            capture_output=True, text=True, env=SH_ENV,
        )

    def test_editable_shapes(self) -> None:
        for text in (
            '[tools]\npython = "3.12"\n',
            "[task_config]\n",
            "[task_config]\nincludes = []\n",
            "[task_config] # mine\nincludes = [\"a.toml\", 'b/*.toml'] # keep\n",
            '[task_config]\nincludes = [\n  "a.toml",\n]\n\n[env]\nX = "1"\n',
        ):
            with self.subTest(text=text):
                proc = self.install(text)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                result = self.config.read_text(encoding="utf-8")
                self.assertEqual(result.count(ENTRY), 1, result)
                self.assertEqual(result.count("[task_config]"), 1, result)
                for kept in ("a.toml", "b/*.toml", 'python = "3.12"', 'X = "1"'):
                    if kept in text:
                        self.assertIn(kept, result)
                try:
                    import tomllib
                except ImportError:  # Python < 3.11
                    continue
                self.assertIn(ENTRY, tomllib.loads(result)["task_config"]["includes"])

    def test_unsafe_shapes_are_left_untouched(self) -> None:
        for text in (
            'task_config.includes = ["a.toml"]\n',
            'task_config = { includes = ["a.toml"] }\n',
            '[task_config]\nincludes = ["~/tasks/[ab]*.toml"]\n',
            '[task_config]\nincludes = ["a.toml",\n  "b.toml"]\n',
            '["task_config"]\nincludes = []\n',
        ):
            with self.subTest(text=text):
                proc = self.install(text)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(ENTRY, proc.stderr)
                self.assertEqual(self.config.read_text(encoding="utf-8"), text)

    def test_array_of_tables_header_ends_task_config(self) -> None:
        proc = self.install('[task_config]\ndir = "x"\n\n[[hooks.enter]]\nscript = "echo hi"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        try:
            import tomllib
        except ImportError:  # Python < 3.11
            self.skipTest("tomllib not available")
        data = tomllib.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(data["task_config"]["includes"], [ENTRY])
        self.assertEqual(data["hooks"]["enter"], [{"script": "echo hi"}])

    def test_symlinked_config_stays_a_symlink(self) -> None:
        real = Path(self.tmp.name) / "dotfiles.toml"
        real.write_text('[tools]\npython = "3.12"\n', encoding="utf-8")
        try:
            self.config.symlink_to(real)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        for extra, present in (((), True), (("--uninstall",), False)):
            proc = self.run_script(*extra)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(self.config.is_symlink())
            self.assertEqual(ENTRY in real.read_text(encoding="utf-8"), present)


if __name__ == "__main__":
    unittest.main()
