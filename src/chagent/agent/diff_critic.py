"""Independent clean-context Diff Critic for non-trivial code changes (M2-5).

Disabled by default (``CHAGENT_DIFF_CRITIC=off``). When enabled and a run
crosses the non-trivial change threshold (>= 2 files or >= 30 changed lines),
sends one tool-free, history-free review request containing only the user's
original request, the workspace diff, and the test summary. If high-confidence
blocking defects are found, returns at most one revision prompt to the main
agent. Any error or timeout fails open so delivery is never blocked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID

from chagent.domain.messages import SystemMessage, TextContent, UserMessage
from chagent.models.base import Model, ModelClient, ModelRequest
from chagent.models.events import DoneEvent, ErrorEvent

MIN_FILES_THRESHOLD = 2
MIN_LINES_THRESHOLD = 30
MAX_DIFF_CHARS = 12_000
MAX_ISSUES = 5
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


@dataclass(frozen=True, slots=True)
class CriticVerdict:
    passed: bool
    issues: tuple[str, ...] = field(default_factory=tuple)
    raw: str = ""

    def revision_prompt(self) -> str:
        bullets = "\n".join(f"- {issue}" for issue in self.issues[:MAX_ISSUES])
        return (
            "Independent diff review found potential blocking issues before completion:\n"
            f"{bullets}\n"
            "Verify these against the request and code, fix any real defects, re-run tests, and then conclude."
        )


def diff_critic_enabled() -> bool:
    return os.environ.get("CHAGENT_DIFF_CRITIC", "off").strip().lower() in {"on", "true", "1", "yes"}


def should_run_critic(
    changed_files: int,
    changed_lines: int,
    *,
    critic_runs: int,
    remaining_turns: int,
) -> bool:
    if not diff_critic_enabled():
        return False
    if critic_runs >= 1 or remaining_turns < 2:
        return False
    return changed_files >= MIN_FILES_THRESHOLD or changed_lines >= MIN_LINES_THRESHOLD


def collect_diff_excerpt(workspace: Path, changed_files: Sequence[str], *,
                         max_chars: int = MAX_DIFF_CHARS, expected_identity=None) -> str:
    """Collect a bounded git diff for changed files, falling back to file excerpts."""
    from chagent.tools.workspace import WorkspaceFS
    fs = WorkspaceFS(workspace, expected_identity=expected_identity)
    files = []
    for raw in changed_files[:20]:
        try:
            path = "/".join(fs.parts(raw))
        except (ValueError, PermissionError):
            continue
        if path and path not in files:
            files.append(path)
    if not files or max_chars <= 0:
        return ""
    chunks = []
    # Allocate space per path so a large tracked diff cannot hide new files.
    from time import monotonic
    deadline = monotonic() + 3
    for rel in files:
        text = ""
        if monotonic() < deadline:
            try:
                completed = subprocess.run(
                    ["git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", rel],
                    cwd=workspace, capture_output=True, text=True, errors="replace",
                    timeout=max(.01, deadline - monotonic()), check=False)
                if completed.returncode == 0:
                    text = completed.stdout
            except (OSError, subprocess.TimeoutExpired):
                pass
        if not text:
            try:
                text = fs.read(rel).decode("utf-8", errors="replace")
            except (OSError, ValueError):
                text = "[deleted or unavailable]"
        chunks.append((f"=== {rel} ===\n" + text)[:max_chars // len(files) - 1])
    return "\n".join(chunks)[:max_chars]


def parse_critic_response(text: str) -> CriticVerdict:
    cleaned = text.strip()
    fence = _FENCE_RE.search(cleaned)
    if fence is not None:
        cleaned = fence.group(1).strip()
    try:
        payload = json.loads(cleaned)
    except ValueError:
        return CriticVerdict(passed=True, raw=text)
    if not isinstance(payload, dict):
        return CriticVerdict(passed=True, raw=text)
    verdict = str(payload.get("verdict", "pass")).strip().lower()
    raw_issues = payload.get("issues") or []
    issues: list[str] = []
    if isinstance(raw_issues, list):
        for item in raw_issues[:MAX_ISSUES]:
            text_item = str(item).strip()
            if text_item:
                issues.append(text_item[:300])
    if verdict in {"revise", "fail", "reject"} and issues:
        return CriticVerdict(passed=False, issues=tuple(issues), raw=text)
    return CriticVerdict(passed=True, raw=text)


def build_critic_request(
    model: Model,
    *,
    user_request: str,
    diff_text: str,
    test_summary: str,
    workspace: Path | None = None,
    run_id: UUID | None = None,
) -> ModelRequest:
    system = SystemMessage(
        "You are an independent code reviewer inspecting a completed change in a clean context. "
        "Do not suggest style nits or speculative refactors. Report ONLY high-confidence blocking "
        "defects: unmet user requirements, logic bugs, broken edge cases, or missing error handling. "
        "Respond with strict JSON only: "
        '{"verdict": "pass", "issues": []} or {"verdict": "revise", "issues": ["concise issue"]}.',
        0,
    )
    payload = json.dumps({
        "user_request": user_request[:4000],
        "test_summary": test_summary or "none reported",
        "diff": diff_text,
    }, ensure_ascii=False)
    return ModelRequest(
        model=model,
        max_tokens=min(model.max_tokens, 512),
        purpose="diff_critic",
        messages=[system, UserMessage(payload, 0)],
        workspace=workspace,
        run_id=run_id,
    )


async def run_diff_critic(
    client: ModelClient,
    model: Model,
    *,
    user_request: str,
    diff_text: str,
    test_summary: str,
    workspace: Path | None = None,
    run_id: UUID | None = None,
    timeout: float = 30.0,
    recorder=None, iteration=0,
) -> CriticVerdict:
    if not diff_text.strip():
        return CriticVerdict(passed=True)
    request = build_critic_request(
        model, user_request=user_request, diff_text=diff_text,
        test_summary=test_summary, workspace=workspace, run_id=run_id,
    )
    if recorder is not None:
        from chagent.context.builder import BuiltContext
        from chagent.context.tokens import HeuristicTokenCounter
        from chagent.domain.context import ContextSnapshot
        counter = HeuristicTokenCounter()
        tokens = counter.count(request.messages)
        snapshot = ContextSnapshot("diff_critic", [], len(request.messages), tokens, counter.name,
                                   model.context_window - request.max_tokens, request.max_tokens, 0, None)
        # Reserve the slot immediately beyond the main loop's [0, max_turns) range.
        from dataclasses import replace
        call_id = await recorder.start_model_call(run_id, iteration, BuiltContext(
            replace(request, workspace=None, run_id=None), snapshot))
    final = stream = None
    status = "failed"
    try:
        async with asyncio.timeout(timeout):
            stream = client.stream(request)
            async for event in stream:
                if isinstance(event, DoneEvent):
                    final = event.message
                    if event.reason == "stop":
                        status = "completed"
                    break
                if isinstance(event, ErrorEvent):
                    final = event.error
                    break
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception:
        return CriticVerdict(passed=True)
    finally:
        try:
            if close := getattr(stream, "aclose", None):
                with suppress(Exception):
                    async with asyncio.timeout(2):
                        await close()
        finally:
            if recorder is not None:
                await recorder.finish_critic(run_id, call_id, final, status)
    if status != "completed":
        return CriticVerdict(passed=True)
    text = "\n".join(block.text for block in final.content if isinstance(block, TextContent)).strip()
    return parse_critic_response(text)
