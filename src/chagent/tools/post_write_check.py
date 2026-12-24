"""Fast host-side static syntax/lint checks run right after file writes.

Designed for zero-turn feedback on ``write_file``, ``edit_file`` and
``apply_patch``: every check is bounded by a tight wall-clock budget (default
300ms) and only reports high-confidence syntax or fatal undefined-name issues
so partial edits never drown in style noise.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from functools import lru_cache
import json
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic
import tomllib

MAX_CHECK_BYTES = 1_048_576
MAX_ISSUES = 10
DEFAULT_TIMEOUT_MS = 300
_RUFF_FATAL_RULES = "E9,F63,F7,F82"


@lru_cache(maxsize=1)
def _find_ruff() -> str | None:
    venv_ruff = Path(sys.executable).parent / "ruff"
    if venv_ruff.is_file():
        return str(venv_ruff)
    return shutil.which("ruff")


def _check_python(abs_path: Path, rel_path: str, source: str, deadline: float) -> list[str]:
    try:
        ast.parse(source, filename=rel_path)
    except SyntaxError as error:
        line = error.lineno or 1
        col = error.offset or 1
        return [f"{rel_path}:{line}:{col}: SyntaxError: {error.msg}"]
    ruff = _find_ruff()
    remaining = deadline - monotonic()
    if not ruff or remaining < 0.03:
        return []
    try:
        completed = subprocess.run(
            [ruff, "check", "--select", _RUFF_FATAL_RULES, "--output-format", "concise",
             "--no-cache", "--no-fix", str(abs_path)],
            capture_output=True, text=True, timeout=remaining, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode == 0:
        return []
    issues: list[str] = []
    prefix = str(abs_path)
    for raw in completed.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith(("Found ", "[*]", "No fixes")):
            continue
        if line.startswith(prefix):
            line = rel_path + line[len(prefix):]
        issues.append(line)
        if len(issues) >= MAX_ISSUES:
            break
    return issues


def _check_json(rel_path: str, source: str) -> list[str]:
    try:
        json.loads(source)
    except json.JSONDecodeError as error:
        return [f"{rel_path}:{error.lineno}:{error.colno}: JSONDecodeError: {error.msg}"]
    return []


def _check_toml(rel_path: str, source: str) -> list[str]:
    try:
        tomllib.loads(source)
    except tomllib.TOMLDecodeError as error:
        return [f"{rel_path}: TOMLDecodeError: {error}"]
    return []


def _check_yaml(rel_path: str, source: str) -> list[str]:
    try:
        import yaml
    except ImportError:
        return []
    try:
        list(yaml.safe_load_all(source))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        problem = getattr(error, "problem", None) or str(error).splitlines()[0]
        if mark is not None:
            return [f"{rel_path}:{mark.line + 1}:{mark.column + 1}: YAMLError: {problem}"]
        return [f"{rel_path}: YAMLError: {problem}"]
    return []


def check_written_files(
    workspace: Path,
    relative_paths: Sequence[str],
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> list[str]:
    """Run fast host-side static checks on recently written workspace files."""
    if not relative_paths or timeout_ms <= 0:
        return []
    deadline = monotonic() + timeout_ms / 1000.0
    issues: list[str] = []
    seen: set[str] = set()
    for rel_path in relative_paths:
        if not rel_path or rel_path in seen or monotonic() >= deadline:
            continue
        seen.add(rel_path)
        suffix = Path(rel_path).suffix.lower()
        if suffix not in {".py", ".json", ".toml", ".yaml", ".yml"}:
            continue
        abs_path = workspace / rel_path
        try:
            if not abs_path.is_file() or abs_path.stat().st_size > MAX_CHECK_BYTES:
                continue
            source = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if suffix == ".py":
            found = _check_python(abs_path, rel_path, source, deadline)
        elif suffix == ".json":
            found = _check_json(rel_path, source)
        elif suffix == ".toml":
            found = _check_toml(rel_path, source)
        else:
            found = _check_yaml(rel_path, source)
        for item in found:
            issues.append(item)
            if len(issues) >= MAX_ISSUES:
                return issues
    return issues


def format_static_check_issues(issues: Sequence[str]) -> str:
    if not issues:
        return ""
    return "\n[Static check issues]\n" + "\n".join(issues)
