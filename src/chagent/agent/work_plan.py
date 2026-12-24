"""Choose next steps from committed tool results. No tool dispatch or grants.

All advice is fixed text. File contents, model arguments and tool output can
supply evidence, but cannot be interpolated into instructions.
"""

from dataclasses import dataclass, field
from enum import Enum

from chagent.domain.messages import ToolCall
from chagent.tools.base import AgentToolResult
from chagent.tools.registry import ToolRegistry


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
    revision: int = 0
    pending_check: bool = False
    next_step: str = ""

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
        self.next_step = next((step.value for step in _Step if step in steps), "") if steps else ""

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
        elif call.name in {"exec_command", "host_exec", "process", "host_process"}:
            if details.get("running") is True:
                return _Step.WAIT
            if details.get("exit_code") not in (None, 0):
                return _Step.CORRECT
        elif call.name in {"list_dir", "read_file", "glob", "grep"}:
            return _Step.ACT
        return None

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
            return None
        counts = details.get("counts")
        if not isinstance(counts, dict) or not counts.get("passed") or counts.get("failed") or counts.get("errors"):
            return _Step.DISCOVER
        self.failures.pop(scope, None)
        self.pending_check = False
        return _Step.REVIEW
