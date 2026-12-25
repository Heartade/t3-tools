"""Repository validation script for t3-tools.

Checks:
1. All `skills/*/SKILL.md` files have valid YAML frontmatter with matching `name` and non-empty `description`.
2. All `tools/*/mise.tasks.toml` files define `t3-tools:<tool>...` namespaced tasks.
3. Runs unittest suites under `tools/*/tests/`.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], List[str]]:
    errors: List[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, ["missing opening '---' YAML frontmatter delimiter"]
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, ["missing closing '---' YAML frontmatter delimiter"]

    data: Dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data, errors


def validate_skills() -> List[str]:
    errors: List[str] = []
    skills_dir = ROOT / "skills"
    if not skills_dir.is_dir():
        return ["missing skills/ directory"]

    skill_dirs = sorted(p for p in skills_dir.iterdir() if p.is_dir())
    if not skill_dirs:
        return ["no skills found under skills/"]

    for skill_dir in skill_dirs:
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"{skill_dir.relative_to(ROOT)}: missing SKILL.md")
            continue
        text = skill_md.read_text(encoding="utf-8")
        fm, fm_errors = parse_frontmatter(text)
        for err in fm_errors:
            errors.append(f"{skill_md.relative_to(ROOT)}: {err}")
        name = fm.get("name", "")
        desc = fm.get("description", "")
        if not name:
            errors.append(f"{skill_md.relative_to(ROOT)}: frontmatter missing 'name'")
        elif name != skill_dir.name:
            errors.append(
                f"{skill_md.relative_to(ROOT)}: frontmatter name '{name}' does not match directory '{skill_dir.name}'"
            )
        elif not SKILL_NAME_RE.match(name):
            errors.append(f"{skill_md.relative_to(ROOT)}: invalid skill name '{name}'")
        if not desc:
            errors.append(f"{skill_md.relative_to(ROOT)}: frontmatter missing 'description'")
    return errors


def validate_tool_tasks() -> List[str]:
    errors: List[str] = []
    tools_dir = ROOT / "tools"
    if not tools_dir.is_dir():
        return ["missing tools/ directory"]

    tool_dirs = sorted(p for p in tools_dir.iterdir() if p.is_dir())
    if not tool_dirs:
        return ["no tools found under tools/"]

    header_re = re.compile(r'^\[\s*"([^"]+)"\s*\]\s*$')
    for tool_dir in tool_dirs:
        tasks_file = tool_dir / "mise.tasks.toml"
        if not tasks_file.is_file():
            errors.append(f"{tool_dir.relative_to(ROOT)}: missing mise.tasks.toml")
            continue
        expected_prefix = f"t3-tools:{tool_dir.name}"
        found_tasks: List[str] = []
        for line in tasks_file.read_text(encoding="utf-8").splitlines():
            match = header_re.match(line.strip())
            if match:
                task_name = match.group(1)
                found_tasks.append(task_name)
                if task_name != expected_prefix and not task_name.startswith(expected_prefix + ":"):
                    errors.append(
                        f"{tasks_file.relative_to(ROOT)}: task '{task_name}' must start with '{expected_prefix}'"
                    )
        if not found_tasks:
            errors.append(f"{tasks_file.relative_to(ROOT)}: defines no tasks")
    return errors


def run_tool_tests() -> List[str]:
    errors: List[str] = []
    tools_dir = ROOT / "tools"
    if not tools_dir.is_dir():
        return errors

    for tool_dir in sorted(p for p in tools_dir.iterdir() if p.is_dir()):
        tests_dir = tool_dir / "tests"
        src_dir = tool_dir / "src"
        if not tests_dir.is_dir():
            continue
        env = os.environ.copy()
        if src_dir.is_dir():
            env["PYTHONPATH"] = str(src_dir)
        print(f"Running tests for tools/{tool_dir.name} ...")
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(tests_dir), "-v"],
            env=env,
        )
        if proc.returncode != 0:
            errors.append(f"tools/{tool_dir.name}: unit tests failed (exit {proc.returncode})")
    return errors


def run_script_tests() -> List[str]:
    print("Running tests for scripts ...")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "scripts" / "tests"), "-v"]
    )
    return [] if proc.returncode == 0 else [f"scripts: unit tests failed (exit {proc.returncode})"]


def validate_posix_scripts() -> List[str]:
    errors: List[str] = []
    posix_scripts = [ROOT / "bin" / "t3-tools", ROOT / "scripts" / "install.sh"]
    sh_exe = shutil.which("sh") if os.name != "nt" else None
    git_exe = shutil.which("git")
    for script in posix_scripts:
        if not script.is_file():
            errors.append(f"{script.relative_to(ROOT)}: missing POSIX script")
            continue
        raw = script.read_bytes()
        if b"\r\n" in raw:
            errors.append(f"{script.relative_to(ROOT)}: contains CRLF line endings (must be LF)")
        if git_exe and (ROOT / ".git").exists():
            rel = script.relative_to(ROOT).as_posix()
            proc = subprocess.run(
                [git_exe, "-C", str(ROOT), "check-attr", "eol", "--", rel], capture_output=True, text=True
            )
            if proc.returncode == 0 and not proc.stdout.strip().endswith(": lf"):
                errors.append(
                    f"{rel}: .gitattributes must set 'eol=lf' (Git for Windows checks out CRLF by default)"
                )
        if os.name != "nt":
            if not os.access(script, os.X_OK):
                errors.append(f"{script.relative_to(ROOT)}: missing executable bit (+x)")
            if sh_exe:
                proc = subprocess.run([sh_exe, "-n", str(script)], capture_output=True, text=True)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip()
                    errors.append(f"{script.relative_to(ROOT)}: sh -n failed: {detail}")
    return errors


def main() -> int:
    errors: List[str] = []
    errors.extend(validate_skills())
    errors.extend(validate_tool_tasks())
    errors.extend(validate_posix_scripts())
    errors.extend(run_tool_tests())
    errors.extend(run_script_tests())

    if errors:
        print("\nValidation FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("\nValidation OK: skills, mise task namespaces, POSIX scripts, and tool tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
