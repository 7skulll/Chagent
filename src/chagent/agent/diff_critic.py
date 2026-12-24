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


def collect_diff_excerpt(workspace: Path, changed_files: Sequence[str], *, max_chars: int = MAX_DIFF_CHARS) -> str:
    """Collect a bounded git diff for changed files, falling back to file excerpts."""
    files = [f for f in changed_files if f][:20]
    if not files:
        return ""
    try:
        completed = subprocess.run(
            ["git", "diff", "--", *files],
            cwd=workspace, capture_output=True, text=True, timeout=3.0, check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            diff_text = completed.stdout.strip()
            if len(diff_text) > max_chars:
                diff_text = diff_text[:max_chars] + "\n[diff truncated]"
            return diff_text
    except (OSError, subprocess.TimeoutExpired):
        pass

    chunks: list[str] = []
    used = 0
    for rel in files:
        target = workspace / rel
        try:
            if not target.is_file() or target.is_symlink():
                continue
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        room = max(0, max_chars - used - len(rel) - 32)
        if room <= 0:
            break
        excerpt = text if len(text) <= room else text[:room] + "\n[truncated]"
        block = f"=== {rel} ===\n{excerpt}"
        chunks.append(block)
        used += len(block) + 2
    return "\n\n".join(chunks)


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
) -> CriticVerdict:
    if not diff_text.strip():
        return CriticVerdict(passed=True)
    request = build_critic_request(
        model, user_request=user_request, diff_text=diff_text,
        test_summary=test_summary, workspace=workspace, run_id=run_id,
    )
    final = None
    stream = client.stream(request)
    try:
        async with asyncio.timeout(timeout):
            async for event in stream:
                if isinstance(event, DoneEvent):
                    final = event.message
                elif isinstance(event, ErrorEvent):
                    return CriticVerdict(passed=True)
    except BaseException:
        return CriticVerdict(passed=True)
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            with suppress(Exception):
                await close()
    if final is None:
        return CriticVerdict(passed=True)
    text = "\n".join(block.text for block in final.content if isinstance(block, TextContent)).strip()
    return parse_critic_response(text)
