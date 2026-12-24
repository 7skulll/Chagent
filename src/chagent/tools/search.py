"""Bounded workspace search: line-oriented grep and path-oriented glob.

Both tools exist to cut model turns, not to be a general search engine: one
call returns locations, the model then reads only what it needs. Results are
bounded in every dimension (files scanned, matches, line length) so a broad
pattern cannot become an unbounded tool output.
"""

import os
from pathlib import Path
import re
import stat
from fnmatch import fnmatch

from chagent.domain.messages import JsonObject, TextContent
from chagent.tools.base import AgentToolResult
from chagent.tools.filesystem import FileTool
from chagent.tools.workspace import MAX_FILE_BYTES, WorkspaceFS


# Vendored, generated and cache directories are never useful hits and can
# dominate the scan cost of a large workspace.
SKIPPED_DIRECTORIES = frozenset({
    ".chagent", ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
    ".next", "target", ".idea", ".vscode",
})
MAX_SCANNED_FILES = 20_000
MAX_VISITED_PATHS = 50_000
MAX_LINE_CHARS = 300


def _result(text: str, details: JsonObject) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text)], details=details)


class GrepTool(FileTool):
    def __init__(self):
        super().__init__(
            "grep",
            "Search file contents line by line with a Python regular expression and return matching locations "
            "(path:line: text). Skips binary files, files over 1 MiB and vendored/cache directories. "
            "Use this instead of listing directories when you know what to look for.",
            {
                "pattern": {"type": "string", "minLength": 1, "maxLength": 512},
                "path": {"type": "string", "minLength": 1},
                "include": {"type": "string", "minLength": 1, "maxLength": 256},
                "case_sensitive": {"type": "boolean"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
            ["pattern"], read_only=True,
        )

    def handle(self, filesystem: WorkspaceFS, params: JsonObject) -> AgentToolResult:
        pattern = params["pattern"]
        case_sensitive = params.get("case_sensitive", True)
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            regex = re.compile(pattern, flags)
        except re.error as error:
            raise ValueError(f"Invalid regular expression: {error}") from None
        include = params.get("include")
        limit = params.get("max_results", 200)
        root = filesystem.root
        target, is_file = self._target(filesystem, params.get("path", "."))
        # Fast pre-filters skip non-matching files without UTF-8 decode or
        # per-line splitting, while keeping exact line-by-line semantics on hits.
        literal_bytes = (pattern.encode("utf-8")
                         if case_sensitive and re.escape(pattern) == pattern else None)
        prefilter_regex = (re.compile(pattern, flags | re.MULTILINE)
                           if literal_bytes is None and "$" not in pattern else None)
        rows: list[tuple[str, int, str]] = []
        scanned = 0
        truncated = False
        for relative, data in self._sources(target, is_file, root, include, filesystem):
            scanned += 1
            if scanned > MAX_SCANNED_FILES:
                truncated = True
                break
            if data is None or len(data) > MAX_FILE_BYTES or b"\0" in data[:4096]:
                continue
            if literal_bytes is not None and literal_bytes not in data:
                continue
            text = data.decode("utf-8", errors="replace")
            if prefilter_regex is not None and prefilter_regex.search(text) is None:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    rows.append((relative, number, line.strip()[:MAX_LINE_CHARS]))
                    # One extra match proves truncation; an exact hit at the limit
                    # does not.
                    if len(rows) > limit:
                        break
            if len(rows) > limit:
                truncated = True
                break
        if len(rows) > limit:
            truncated = True
            rows = rows[:limit]
        files = len({row[0] for row in rows})
        header = (
            f"Pattern: {pattern}\nMatches: {len(rows)} in {files} files (scanned {scanned} files)"
            + ("\n[Truncated: raise max_results or narrow the pattern]\n" if truncated else "\n")
        )
        body = "\n".join(f"{path}:{line}: {text}" for path, line, text in rows) or "[No match]"
        return _result(header + body, {
            "pattern": pattern, "match_count": len(rows), "file_count": files,
            "scanned_files": scanned, "truncated": truncated,
            "paths": sorted({row[0] for row in rows})[:50],
        })

    @staticmethod
    def _target(filesystem: WorkspaceFS, path: str) -> tuple[Path, bool]:
        parts = filesystem.parts(path)
        target = filesystem.root.joinpath(*parts)
        info = os.lstat(target)
        if stat.S_ISREG(info.st_mode):
            return target, True
        if stat.S_ISDIR(info.st_mode):
            # Validate every component without following symlinks before walking.
            with filesystem.directory(parts):
                pass
            return target, False
        raise PermissionError("Only regular files and directories can be searched")

    @staticmethod
    def _sources(target: Path, is_file: bool, root: Path, include: str | None, filesystem: WorkspaceFS):
        if is_file:
            yield target.relative_to(root).as_posix(), filesystem.read(target.relative_to(root).as_posix())
            return
        for parts, directory in filesystem.walk(filesystem.parts(str(target)), skipped=SKIPPED_DIRECTORIES):
            if directory:
                continue
            relative = Path(*parts).as_posix()
            if include and not (fnmatch(relative, include) or fnmatch(parts[-1], include)):
                continue
            try:
                data = filesystem.read(relative)
            except (OSError, ValueError):
                continue
            yield relative, data



class GlobTool(FileTool):
    def __init__(self):
        super().__init__(
            "glob",
            "List workspace paths matching a glob pattern such as '**/*.py' or 'src/**/test_*.py'. "
            "Returns sorted relative paths; symlinks are never followed or returned. "
            "Use this to discover files instead of running shell find.",
            {
                "pattern": {"type": "string", "minLength": 1, "maxLength": 512},
                "path": {"type": "string", "minLength": 1},
                "include_dirs": {"type": "boolean"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 2000},
            },
            ["pattern"], read_only=True,
        )

    def handle(self, filesystem: WorkspaceFS, params: JsonObject) -> AgentToolResult:
        pattern = params["pattern"]
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise PermissionError("Pattern must stay inside the workspace; pass a relative base instead")
        parts = filesystem.parts(params.get("path", "."))
        with filesystem.directory(parts):
            pass
        limit = params.get("max_results", 200)
        keep_directories = params.get("include_dirs", False)
        found: list[str] = []
        truncated = False
        try:
            pattern_parts = tuple(Path(pattern).parts)
            depth = None if "**" in pattern_parts else len(parts) + len(pattern_parts)
            for candidate, is_directory in filesystem.walk(parts, max_paths=MAX_VISITED_PATHS, max_depth=depth):
                relative_base = Path(*candidate[len(parts):]).as_posix()
                if not _glob_matches(tuple(Path(relative_base).parts), pattern_parts):
                    continue
                if is_directory and not keep_directories:
                    continue
                found.append(Path(*candidate).as_posix())
                if len(found) > limit:
                    truncated = True
                    break
        except (OSError, ValueError) as error:
            raise ValueError(f"Invalid glob pattern: {error}") from None
        found.sort()
        selected = found[:limit]
        header = (
            f"Pattern: {pattern}\nPaths: {len(selected)}"
            + (" (truncated)" if truncated else "") + f"\nBase: {params.get('path', '.')}\n"
        )
        return _result(header + ("\n".join(selected) or "[No match]"), {
            "pattern": pattern, "count": len(selected), "truncated": truncated,
            "paths": selected[:50],
        })


def _glob_matches(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    from functools import lru_cache
    @lru_cache(None)
    def match(i, j):
        if j == len(pattern):
            return i == len(parts)
        if pattern[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch(parts[i], pattern[j]) and match(i + 1, j + 1)
    return match(0, 0)
