"""Choose next steps from committed tool results. No tool dispatch or grants.

All advice is fixed text. File contents, model arguments and tool output can
supply evidence, but cannot be interpolated into instructions.
"""

from dataclasses import dataclass, field
from enum import Enum
import os
from pathlib import Path
import re

from chagent.domain.messages import ToolCall
from chagent.tools.base import AgentToolResult
from chagent.tools.registry import ToolRegistry

MAX_COMPLETION_GATE_BLOCKS = 2
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_./:@-]+$")
SOURCE_EXTENSIONS = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
    ".rb", ".php", ".cs", ".swift", ".scala", ".sh", ".sql",
    ".css", ".scss", ".html", ".vue", ".svelte",
})


def _safe_label(raw: object, *, max_len: int = 96) -> str:
    """Allow only single-token path/test identifiers into advice text."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or len(value) > max_len or not _SAFE_LABEL_RE.match(value):
        return ""
    return value


def _completion_gate_enabled() -> bool:
    return os.environ.get("CHAGENT_COMPLETION_GATE", "on").strip().lower() not in {"off", "false", "0", "no"}


class _Step(Enum):
    # Most important first. One batch can include a refused action, a
    # successful edit and a test, even if the tools ran concurrently.
    INSPECT = "Outcome unknown. Inspect effects safely before any retry. Report uncertainty."
    BLOCKED = "Respect the approval boundary. Do not bypass it. Report any blocked step."
    REPLAN = "Use existing evidence. Change strategy or report the blocker."
    CORRECT = "Diagnose the error. Correct its cause or use a different allowed approach."
    WAIT = "Check the existing process if needed. Do not launch a duplicate."
    DISCOVER = "Confirm which tests ran and inspect the evidence before claiming success."
    DIAGNOSE = "Diagnose the failing check. Fix the cause within scope, then retest."
    RETEST = "Recheck the failed suite and selection after the change. Report any gap."
    VERIFY = "Check the latest change against the request with focused evidence."
    REVIEW = "Check remaining requirements. Report only the scope tested and any skips."
    ACT = "Use the evidence. Take the next dependent step or answer if complete."


@dataclass(slots=True)
class WorkPlan:
    # Track the suite and filter at the revision that failed. A green
    # unrelated check cannot clear it. A later edit invalidates a green check.
    failures: dict[tuple[str, str], int] = field(default_factory=dict)
    failed_tests: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    dirty_files: set[str] = field(default_factory=set)
    changed_files: set[str] = field(default_factory=set)
    changed_lines: int = 0
    last_test_summary: str = ""
    source_modified: bool = False
    revision: int = 0
    pending_check: bool = False
    next_step: str = ""
    gate_blocks: int = 0
    max_gate_blocks: int = MAX_COMPLETION_GATE_BLOCKS
    critic_runs: int = 0

    def observe(self, calls: list[ToolCall], results: list[AgentToolResult], registry: ToolRegistry) -> None:
        steps = set()
        for call, result in zip(calls, results, strict=True):
            step = self._record(call, result, registry)
            if step is not None:
                steps.add(step)
        # Resolve persistent obligations only after processing the entire
        # ordered batch: write then test differs from test then write.
        if self.failures:
            latest = next(reversed(self.failures.values()))
            steps.add(_Step.DIAGNOSE if latest == self.revision else _Step.RETEST)
        if self.pending_check:
            steps.add(_Step.VERIFY)
        chosen = next((step for step in _Step if step in steps), None) if steps else None
        self.next_step = self._format_step(chosen) if chosen is not None else ""

    def _format_step(self, step: _Step) -> str:
        text = step.value
        if step in {_Step.DIAGNOSE, _Step.RETEST}:
            names = self._failed_test_names(limit=3)
            if names:
                text += f" Failing: {', '.join(names)}."
        elif step is _Step.VERIFY and self.dirty_files:
            files = sorted(self.dirty_files)[:4]
            text += f" Modified: {', '.join(files)}."
        return text

    def _failed_test_names(self, *, limit: int = 5) -> list[str]:
        seen: list[str] = []
        for names in self.failed_tests.values():
            for name in names:
                if name not in seen:
                    seen.append(name)
                    if len(seen) >= limit:
                        return seen
        return seen

    def completion_gate_message(self, registry: ToolRegistry, *, remaining_turns: int) -> str | None:
        """Deterministically block premature model_stop when code is unverified or failing."""
        if not _completion_gate_enabled():
            return None
        if remaining_turns < 2 or self.gate_blocks >= self.max_gate_blocks:
            return None
        if registry.get("run_tests") is None:
            return None
        if self.failures:
            self.gate_blocks += 1
            names = self._failed_test_names(limit=5)
            detail = f" ({', '.join(names)})" if names else ""
            return (
                f"Verification gate: failing test checks are still unresolved{detail}. "
                "Fix the failures and run run_tests before concluding."
            )
        if self.pending_check and self.source_modified:
            self.gate_blocks += 1
            files = [f for f in sorted(self.dirty_files) if Path(f).suffix.lower() in SOURCE_EXTENSIONS][:5]
            detail = f" ({', '.join(files)})" if files else ""
            return (
                f"Verification gate: source files were modified without a passing verification run{detail}. "
                "Run run_tests to verify your changes before concluding."
            )
        return None

    def _record(self, call: ToolCall, result: AgentToolResult, registry: ToolRegistry) -> _Step | None:
        details = result.details if isinstance(result.details, dict) else {}
        if result.outcome_unknown:
            return _Step.INSPECT
        if details.get("execution_started") is False:
            return _Step.BLOCKED
        if details.get("repeated"):
            return _Step.REPLAN
        if call.name == "run_tests" and "exit_code" in details:
            return self._record_check(call, details, result.is_error)
        if result.is_error:
            return _Step.CORRECT
        tool = registry.get(call.name)
        if tool is not None and tool.mutates_workspace:
            self.revision += 1
            self.pending_check = True
            self._record_dirty_paths(call, details)
        elif call.name in {"exec_command", "host_exec", "process", "host_process"}:
            if details.get("running") is True:
                return _Step.WAIT
            if details.get("exit_code") not in (None, 0):
                return _Step.CORRECT
        elif call.name in {"list_dir", "read_file", "glob", "grep"}:
            return _Step.ACT
        return None

    def _record_dirty_paths(self, call: ToolCall, details: dict) -> None:
        raw_paths: list[object] = []
        if isinstance(details.get("files"), list):
            for item in details["files"]:
                if isinstance(item, dict) and item.get("path"):
                    raw_paths.append(item["path"])
        elif call.arguments.get("path"):
            raw_paths.append(call.arguments["path"])
        elif details.get("path"):
            raw_paths.append(details["path"])
        for raw in raw_paths:
            label = _safe_label(raw)
            if not label:
                continue
            self.dirty_files.add(label)
            self.changed_files.add(label)
            if Path(label).suffix.lower() in SOURCE_EXTENSIONS:
                self.source_modified = True
        if isinstance(details.get("files"), list):
            for item in details["files"]:
                if isinstance(item, dict):
                    self.changed_lines += int(item.get("added", 0)) + int(item.get("removed", 0))
        elif call.name == "write_file" and isinstance(call.arguments.get("content"), str):
            self.changed_lines += call.arguments["content"].count("\n") + 1
        elif call.name == "edit_file" and isinstance(call.arguments.get("edits"), list):
            for item in call.arguments["edits"]:
                if isinstance(item, dict):
                    old_lines = str(item.get("old_text", "")).count("\n") + 1
                    new_lines = str(item.get("new_text", "")).count("\n") + 1
                    self.changed_lines += max(old_lines, new_lines)

    def _record_check(self, call: ToolCall, details: dict, error: bool) -> _Step | None:
        suite, selection = details.get("suite"), call.arguments.get("selection", "")
        if not isinstance(suite, str) or not isinstance(selection, str):
            return _Step.DISCOVER
        if details["exit_code"] == 5 and suite in {"pytest", "unittest"}:
            return _Step.DISCOVER
        scope = (suite, selection)
        if error or details["exit_code"] != 0:
            # Refresh insertion order so finding the latest failure stays O(1).
            self.failures.pop(scope, None)
            self.failures[scope] = self.revision
            names = []
            for item in (details.get("failures") or [])[:5]:
                if isinstance(item, dict):
                    label = _safe_label(item.get("name"))
                    if label:
                        names.append(label)
            self.failed_tests[scope] = names
            return None
        counts = details.get("counts")
        if not isinstance(counts, dict) or not counts.get("passed") or counts.get("failed") or counts.get("errors"):
            return _Step.DISCOVER
        self.failures.pop(scope, None)
        self.failed_tests.pop(scope, None)
        self.pending_check = False
        self.last_test_summary = (
            f"{suite}: {counts.get('passed', 0)} passed, "
            f"{counts.get('failed', 0)} failed, {counts.get('errors', 0)} errors"
        )
        if not self.failures:
            self.dirty_files.clear()
            self.source_modified = False
        return _Step.REVIEW
