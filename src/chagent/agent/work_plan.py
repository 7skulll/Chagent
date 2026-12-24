"""Choose next steps from committed tool results. No tool dispatch or grants.

All advice is fixed text. File contents, model arguments and tool output can
supply evidence, but cannot be interpolated into instructions.
"""

from dataclasses import dataclass, field
from enum import Enum
import os
import shlex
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


def user_waived(text: str) -> bool:
    return bool(re.search(
        r"(?:^|[，。！？；,;.!?\n])\s*(?:请)?(?:这次)?(?:不要|不用|无需|禁止|别|跳过)(?:运行|执行|跑)?(?:自动化|单元)?测试(?=$|[，。！？；,;.!?\s])"
        r"|(?:^|[.,;!?\n])\s*(?:please )?(?:skip|do not run|don't run) (?:the )?(?:unit )?tests?\s*(?:$|[.,;!?])",
        text, re.I))


def check_passed(details: dict) -> bool:
    counts = details.get("counts") or {}
    return (details.get("exit_code") == 0 and isinstance(counts, dict)
            and isinstance(counts.get("passed"), int) and counts["passed"] > 0
            and not counts.get("failed") and not counts.get("errors") and not details.get("timed_out"))


def covers(scope, failed):
    return scope == failed or (scope[0] == failed[0] and not scope[1])


def command_check(args: dict, details: dict) -> dict | None:
    """Only unfiltered, standalone test runs can establish full-suite coverage."""
    command = args.get("cmd", "")
    if args.get("workdir", ".") != "." or not isinstance(command, str):
        return None
    match = re.fullmatch(r"(?:(?:python3? -m )?pytest|python3? -m unittest(?: discover)?)(?: -q)?", command)
    if not match:
        return None
    from chagent.tools.tests_runner import summarize_pytest, summarize_unittest
    suite = "pytest" if "pytest" in command else "unittest"
    parse = summarize_pytest if suite == "pytest" else summarize_unittest
    counts, failures = parse(details.get("output") or "")
    return {**details, "suite": suite, "counts": counts, "failures": failures}


def syntax_check(args: dict, dirty: set[str]) -> bool:
    """Only recognise standalone syntax checks covering every modified source."""
    command = args.get("cmd", "")
    if not isinstance(command, str) or args.get("workdir", ".") != "." or re.search(r"[;&|<>$\x60\n]", command):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    sources = {str(Path(f)) for f in dirty if Path(f).suffix.lower() in SOURCE_EXTENSIONS}
    if argv[:3] in (["python", "-m", "py_compile"], ["python3", "-m", "py_compile"]):
        targets = argv[3:]
    elif argv[:2] in (["node", "--check"], ["node", "-c"], ["bash", "-n"], ["sh", "-n"]) and len(argv) == 3:
        targets = argv[2:]
    else:
        return False
    return (bool(sources) and all(not f.startswith("-") for f in targets)
            and sources == {str(Path(f)) for f in targets})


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
    user_waived_verification: bool = False
    unavailable: str = ""
    no_suite: bool = False
    exit_codes: dict[tuple[str, str], int] = field(default_factory=dict)

    def outcome(self, registry: ToolRegistry, reason: str = "") -> dict:
        if self.user_waived_verification:
            reason = "user_waived_verification"
        elif not reason:
            reason = self.unavailable
            if not reason and (self.source_modified or self.failures) and registry.get("run_tests") is None:
                reason = "tool_unavailable"
        if reason:
            status = "unverifiable"
        elif self.failures:
            status = "verification_failed"
        elif self.source_modified:
            status = "completed_partial"
            reason = "no_tests" if self.no_suite else "missing_verification"
        else:
            status = "completed_verified"
        return {"verification_outcome": status, "reason": reason,
                "user_waived_verification": self.user_waived_verification,
                "dirty_files": sorted(self.dirty_files) if self.source_modified else [],
                "failures": [{"suite": k[0], "selection": k[1], "exit_code": self.exit_codes[k],
                              "tests": self.failed_tests[k]} for k in self.failures]}

    def observe(self, calls: list[ToolCall], results: list[AgentToolResult], registry: ToolRegistry) -> None:
        steps = set()
        for call, result in zip(calls, results, strict=True):
            step = self._record(call, result, registry)
            if step is not None:
                steps.add(step)
        # Resolve persistent obligations only after processing the entire
        # ordered batch: write then test differs from test then write.
        if self.failures and not self.user_waived_verification and not self.unavailable:
            latest = next(reversed(self.failures.values()))
            steps.add(_Step.DIAGNOSE if latest == self.revision else _Step.RETEST)
        if self.pending_check and not self.user_waived_verification and not self.unavailable:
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
            files = [f for f in sorted(self.dirty_files) if _safe_label(f)][:4]
            if files:
                text += f" Modified: {', '.join(files)}."
        return text

    def _failed_test_names(self, *, limit: int = 5) -> list[str]:
        seen: list[str] = []
        for names in self.failed_tests.values():
            for name in names:
                if _safe_label(name) and name not in seen:
                    seen.append(name)
                    if len(seen) >= limit:
                        return seen
        return seen

    def completion_gate_message(self, registry: ToolRegistry, *, remaining_turns: int) -> str | None:
        """Deterministically block premature model_stop when code is unverified or failing."""
        if not _completion_gate_enabled() or self.user_waived_verification or self.unavailable:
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
            if self.no_suite:
                return ("No automated tests detected. Verify with a minimal syntax check "
                        "or explicitly report that no tests are available.")
            files = [f for f in sorted(self.dirty_files) if _safe_label(f) and Path(f).suffix.lower() in SOURCE_EXTENSIONS][:5]
            detail = f" ({', '.join(files)})" if files else ""
            return (
                f"Verification gate: source files were modified without a passing verification run{detail}. "
                "Run run_tests to verify your changes before concluding."
            )
        return None

    def _record(self, call: ToolCall, result: AgentToolResult, registry: ToolRegistry) -> _Step | None:
        details = result.details if isinstance(result.details, dict) else {}
        check = details if call.name == "run_tests" else None
        if call.name == "exec_command":
            check = command_check(call.arguments, details)
            if check is None and syntax_check(call.arguments, self.dirty_files):
                check = {**details, "suite": "syntax", "counts": {"passed": 1}}
        if check is not None:
            if details.get("repeated"):
                return _Step.REPLAN
            if details.get("execution_started") is False:
                self.unavailable = "approval_denied"
                return _Step.BLOCKED
            if result.outcome_unknown or details.get("timed_out"):
                self.unavailable = "verification_timeout"
                return _Step.INSPECT
            if details.get("exit_code") in (126, 127) or (result.is_error and "exit_code" not in details):
                self.unavailable = "execution_unavailable"
                return _Step.BLOCKED
            if not details.get("running") and "exit_code" in details:
                return self._record_check(call, check, result.is_error)
        if result.outcome_unknown:
            return _Step.INSPECT
        if details.get("execution_started") is False:
            return _Step.BLOCKED
        if details.get("repeated"):
            return _Step.REPLAN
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
        for label in raw_paths:
            if not isinstance(label, str) or not label:
                continue
            self.changed_files.add(label)
            if Path(label).suffix.lower() in SOURCE_EXTENSIONS:
                self.dirty_files.add(label)
                self.source_modified = True
                self.last_test_summary = ""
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
            self.no_suite = True
            return _Step.DISCOVER
        scope = (suite, selection)
        counts = details.get("counts") if isinstance(details.get("counts"), dict) else {}
        if error or details["exit_code"] != 0 or counts.get("failed") or counts.get("errors"):
            # Refresh insertion order so finding the latest failure stays O(1).
            self.failures.pop(scope, None)
            self.failures[scope] = self.revision
            self.exit_codes[scope] = details["exit_code"]
            names = []
            for item in details.get("failures") or []:
                if isinstance(item, dict):
                    label = item.get("name")
                    if isinstance(label, str) and label:
                        names.append(label)
            self.failed_tests[scope] = names
            return None
        if not check_passed(details):
            self.no_suite = True
            return _Step.DISCOVER
        self.unavailable = ""
        self.no_suite = False
        for failed in list(self.failures):
            if covers(scope, failed):
                del self.failures[failed], self.failed_tests[failed], self.exit_codes[failed]
        self.pending_check = False
        self.last_test_summary = (
            f"{suite}: {counts.get('passed', 0)} passed, "
            f"{counts.get('failed', 0)} failed, {counts.get('errors', 0)} errors"
        )
        if not self.failures:
            self.dirty_files.clear()
            self.source_modified = False
        return _Step.REVIEW
