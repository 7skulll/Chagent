"""One test run per call, reduced to a digest the model can act on.

Running the suite is the same work as ``exec_command``; what this tool adds is
(1) suite detection, (2) a bounded, structured summary so failure output does
not flood the context, and (3) a single process-group lifetime, so a hung test
run cannot outlive the call.
"""

import asyncio
from contextlib import suppress
import os
from pathlib import Path
import re
import signal as signals
import sys
from time import monotonic, time_ns
from uuid import uuid4

from chagent.domain.messages import JsonObject, TextContent
from chagent.tools.base import AgentTool, AgentToolResult, AgentToolUpdateCallback
from chagent.tools.context import ToolContext
from chagent.tools.sandbox import Sandbox


MAX_CAPTURE_BYTES = 262_144
OUTPUT_TAIL_CHARS = 4_000
MAX_MESSAGE_CHARS = 600
MAX_TRACEBACK_CHARS = 800


def detect_suite(workspace: Path, *, fallback: str = "pytest") -> str:
    """Pick a runner from the files present; never guesses beyond a clear signal."""
    from chagent.tools.workspace import WorkspaceFS
    filesystem = WorkspaceFS(workspace)
    for marker in ("pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg"):
        candidate = workspace / marker
        if candidate.is_file():
            try:
                if "pytest" in filesystem.read(marker).decode("utf-8", errors="replace"):
                    return "pytest"
            except (OSError, ValueError):
                pass
    if (workspace / "go.mod").is_file():
        return "go"
    if (workspace / "pom.xml").is_file():
        return "maven"
    if (workspace / "gradlew").is_file() or (workspace / "build.gradle").is_file() or (workspace / "build.gradle.kts").is_file():
        return "gradle"
    if (workspace / "Cargo.toml").is_file():
        return "cargo"
    package = workspace / "package.json"
    if package.is_file():
        try:
            import json

            package_data = json.loads(filesystem.read("package.json").decode("utf-8"))
            scripts = package_data.get("scripts") if isinstance(package_data, dict) else {}
        except (OSError, ValueError):
            scripts = {}
        if isinstance(scripts, dict) and "test" in scripts:
            return "npm"
    for directory in ("tests", "test"):
        if any((workspace / directory).glob("test*.py")):
            return "unittest"
    if any(workspace.glob("test_*.py")):
        return "unittest"
    return fallback


def _python(workspace: Path) -> str:
    """Prefer the project's own interpreter, then the one running this process."""
    for candidate in (workspace / ".venv/bin/python", workspace / "venv/bin/python"):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def build_command(suite: str, workspace: Path, selection: str | None) -> list[str]:
    if suite in {"pytest", "unittest"}:
        interpreter = _python(workspace)
        if suite == "pytest":
            command = [interpreter, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
            return command + (["-k", selection] if selection else [])
        base = "tests" if (workspace / "tests").is_dir() else ("test" if (workspace / "test").is_dir() else ".")
        # No -t: a top-level dir makes discovery require an importable package,
        # which would reject the common bare tests/ layout. ``python -m`` already
        # puts the workspace on sys.path, so application imports still resolve.
        command = [interpreter, "-m", "unittest", "discover", "-s", base]
        return command + (["-k", selection] if selection else [])
    if suite == "npm":
        return ["npm", "test", "--silent"] + ([selection] if selection else [])
    if suite == "maven":
        return ["mvn", "-B", "-ntp", "test"] + ([f"-Dtest={selection}"] if selection else [])
    if suite == "gradle":
        executable = "./gradlew" if (workspace / "gradlew").is_file() else "gradle"
        return [executable, "test", "--console=plain", "--info"] + (["--tests", selection] if selection else [])
    if suite == "go":
        return ["go", "test", "-v", "./..."] + (["-run", selection] if selection else [])
    if suite == "cargo":
        return ["cargo", "test", "-q"] + ([selection] if selection else [])
    raise ValueError(f"Unsupported suite: {suite}")


def summarize_external(suite: str, output: str) -> dict:
    """Require positive runner evidence. A successful build alone proves nothing."""
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    if suite == "go":
        passed = len(re.findall(r"^--- PASS: ", output, re.M))
        return {"passed": passed, "failed": len(re.findall(r"^--- FAIL: ", output, re.M)), "errors": 0}
    if suite == "maven":
        rows = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)", output)
        if rows:
            total, failed, errors, skipped = map(int, rows[-1])
            return {"passed": total - failed - errors - skipped, "failed": failed, "errors": errors}
    if suite == "gradle":
        totals = re.findall(r"(\d+) tests? completed(?:, (\d+) failed)?(?:, (\d+) skipped)?", output)
        if totals:
            total, failed, skipped = (int(x or 0) for x in totals[-1])
            return {"passed": total - failed - skipped, "failed": failed, "errors": 0}
        rows = re.findall(r"^\S.* > .* (PASSED|FAILED|SKIPPED)$", output, re.M)
        return {"passed": rows.count("PASSED"), "failed": rows.count("FAILED"), "errors": 0}
    if suite in {"cargo", "npm"}:
        summaries = [line for line in output.splitlines() if re.search(
            r"test result:|^\s*Tests\s*:?\s+|^# (pass|fail) |^\s*\d+ (passing|failing)", line)]
        text = "\n".join(summaries)

        def total(pattern):
            return sum(int(n) for n in re.findall(pattern, text))

        return {"passed": total(r"(\d+) (?:passed|passing)") + total(r"# pass (\d+)"),
                "failed": total(r"(\d+) (?:failed|failing)") + total(r"# fail (\d+)"), "errors": 0}
    return {}


def gradle_report_counts(fs, started_ns: int) -> dict:
    """Gradle can omit successful test totals. Use only fresh local JUnit reports."""
    totals = {"passed": 0, "failed": 0, "errors": 0}
    directory = ("build", "test-results", "test")
    try:
        for parts, is_dir in fs.walk(directory, max_paths=1000, max_depth=4):
            if is_dir or not parts[-1].startswith("TEST-") or not parts[-1].endswith(".xml"):
                continue
            path = "/".join(parts)
            with fs.parent(path) as (parent, name):
                if os.stat(name, dir_fd=parent, follow_symlinks=False).st_mtime_ns < started_ns:
                    continue
            # Only the bounded opening tag is needed. Do not expand XML entities.
            head = fs.read_prefix(path, 4096).decode("utf-8", "replace")
            tag = re.match(r"\s*(?:<\?xml[^>]*>\s*)?<testsuite\s+([^>]+)>", head)
            if not tag:
                return {}
            fields = dict(re.findall(r'\b(tests|skipped|failures|errors)="(\d{1,9})"', tag[1]))
            tests, skipped, failed, errors = (int(fields[k]) for k in ("tests", "skipped", "failures", "errors"))
            totals["passed"] += tests - skipped - failed - errors
            totals["failed"] += failed
            totals["errors"] += errors
    except (OSError, KeyError, ValueError):
        return {}
    return totals


def _count(text: str, word: str) -> int:
    match = re.search(rf"(\d+) {word}\b", text)
    return int(match.group(1)) if match else 0


def _compact_traceback(lines: list[str], *, max_lines: int = 10) -> str:
    kept = [line.rstrip() for line in lines if line.strip()]
    if len(kept) > max_lines:
        kept = kept[-max_lines:]
    text = "\n".join(kept)
    if len(text) > MAX_TRACEBACK_CHARS:
        text = "…" + text[-(MAX_TRACEBACK_CHARS - 1):]
    return text


def _pytest_failure_blocks(output: str) -> dict[str, tuple[str, str]]:
    """Map pytest failure headers (``___ test_name ___``) to ``(location, traceback)``."""
    blocks: dict[str, tuple[str, str]] = {}
    for match in re.finditer(
        r"^_{3,}\s+(.+?)\s+_{3,}\n(.*?)(?=\n_{3,}\s|\n={3,}\s|\Z)",
        output, re.M | re.S,
    ):
        header = match.group(1).strip()
        body_lines = match.group(2).strip().splitlines()
        location = ""
        for line in body_lines:
            loc = re.match(r"^([^\s:][^:]*:\d+):", line.strip())
            if loc:
                location = loc.group(1)
        tb = _compact_traceback(body_lines)
        blocks[header] = (location, tb)
    return blocks


def _match_pytest_block(node_id: str, blocks: dict[str, tuple[str, str]]) -> tuple[str, str]:
    if not blocks:
        return "", ""
    # pytest node id is e.g. "tests/test_app.py::TestCls::test_fn" while the
    # section header is "TestCls.test_fn" or "test_fn".
    parts = node_id.split("::")
    candidates = [node_id]
    if len(parts) >= 2:
        candidates.append(".".join(parts[1:]))
        candidates.append(parts[-1])
    for key in candidates:
        if key in blocks:
            return blocks[key]
    tail = parts[-1]
    for key, value in blocks.items():
        if key == tail or key.endswith(f".{tail}") or tail in key:
            return value
    return "", ""


def summarize_pytest(output: str) -> tuple[dict, list[dict]]:
    # A failure traceback can include earlier output such as "99 passed".
    # Only the runner's summary carries a duration and final totals.
    summary = ""
    for match in re.finditer(r"^=*[ ]*(\d+ [^\n]*?) in [0-9.]+s\b", output, re.M):
        summary = match.group(1)
    counts = {"passed": _count(summary, "passed"), "failed": _count(summary, "failed"),
              "errors": _count(summary, "error") + _count(summary, "errors")}
    for name in ("skipped", "xfailed", "xpassed", "deselected"):
        if value := _count(summary, name):
            counts[name] = value
    blocks = _pytest_failure_blocks(output)
    failures = []
    for pattern in (r"^FAILED (\S+)(?: - (.*))?$", r"^ERROR (\S+)(?: - (.*))?$"):
        for match in re.finditer(pattern, output, re.M):
            name, message = match.group(1), (match.group(2) or "").strip()
            location, tb = _match_pytest_block(name, blocks)
            entry = {"name": name, "message": (message or "collection error")[:MAX_MESSAGE_CHARS]}
            if location:
                entry["location"] = location
            if tb:
                entry["traceback"] = tb
            failures.append(entry)
    return counts, failures


def summarize_unittest(output: str) -> tuple[dict, list[dict]]:
    total, summary = 0, ""
    for match in re.finditer(r"^Ran (\d+) tests?[^\n]*\n\s*(?:FAILED|OK)\b(?: \(([^\n]*)\))?", output, re.M):
        total, summary = int(match.group(1)), match.group(2) or ""
    counts = {"passed": 0, "failed": 0, "errors": 0}
    for name, value in re.findall(r"(unexpected successes|expected failures|failures|errors|skipped)=(\d+)", summary):
        key = "failed" if name == "failures" else name.replace(" ", "_")
        counts[key] = int(value)
    counts["passed"] = max(0, total - sum(counts.values()))
    found = []
    for match in re.finditer(r"^(FAIL|ERROR): (\S+) \((.*?)\)\n(.*?)(?=\n(?:FAIL|ERROR): |\n-{20,}|\Z)",
                             output, re.M | re.S):
        _, name, location, block = match.groups()
        raw_lines = [line for line in block.strip().splitlines() if line.strip()]
        detail = [line.strip() for line in raw_lines]
        frame = ""
        for line in detail:
            frame_match = re.match(r'^File "([^"]+)", line (\d+)', line)
            if frame_match:
                frame = f"{frame_match.group(1)}:{frame_match.group(2)}"
        # 3.11+ already reports the full id inside the parentheses.
        label = location if location.endswith(f".{name}") else f"{location}.{name}"
        entry = {"name": label, "message": (detail[-1] if detail else "")[:MAX_MESSAGE_CHARS]}
        if frame:
            entry["location"] = frame
        if len(raw_lines) > 1:
            entry["traceback"] = _compact_traceback(raw_lines)
        found.append(entry)
    return counts, found


class RunTestsTool(AgentTool):
    def __init__(self, sandbox: Sandbox | None = None):
        self.sandbox = sandbox
        super().__init__(
            name="run_tests", label="Run tests",
            description="Run the project's test suite once and return a compact digest: counts plus the first "
                        "failures with file and assertion message. Detects pytest, unittest, Maven, Gradle, npm, go or cargo. "
                        "Prefer this over repeating shell commands: one call per verification, not one per rerun.",
            parameters={
                "type": "object", "properties": {
                    "suite": {"type": "string", "enum": ["auto", "pytest", "unittest", "maven", "gradle", "npm", "go", "cargo"]},
                    "selection": {"type": "string", "minLength": 1, "maxLength": 256},
                    "timeout_ms": {"type": "integer", "minimum": 1000, "maximum": 300_000},
                    "max_failures": {"type": "integer", "minimum": 1, "maximum": 20},
                }, "required": [], "additionalProperties": False,
            }, requires_workspace=True, requires_host_execution=True, execution_mode="sequential",
        )

    def execution_timeout(self, params: JsonObject) -> float:
        default = 300_000 if params.get("suite", "auto") in {"auto", "maven", "gradle"} else 120_000
        return params.get("timeout_ms", default) / 1000 + 10

    async def execute(
        self, tool_call_id: str, params: JsonObject, signal: asyncio.Event | None = None,
        on_update: AgentToolUpdateCallback | None = None, *, context: ToolContext | None = None,
    ) -> AgentToolResult:
        if context is None:
            raise PermissionError("A session workspace is required")
        if signal is not None and signal.is_set():
            raise asyncio.CancelledError()
        from chagent.tools.workspace import WorkspaceFS
        filesystem = WorkspaceFS(context.workspace, expected_identity=context.workspace_identity)
        workspace = filesystem.root
        suite = params.get("suite", "auto")
        suite = detect_suite(workspace) if suite == "auto" else suite
        command = build_command(suite, workspace, params.get("selection"))
        if self.sandbox is not None and self.sandbox.settings.host_controller and suite in {"pytest", "unittest"}:
            project_venv = workspace / ".venv" / "pyvenv.cfg"
            linux_venv = project_venv.is_file() and "/usr/local" in project_venv.read_text(errors="replace")
            command[0] = str(workspace / ".venv/bin/python") if linux_venv else "python3"
        child_env = self.sandbox.environment(workspace, owner=context.run_id) if self.sandbox is not None else None
        if child_env is not None and suite in {"unittest", "pytest"}:
            child_env = {**child_env, "PYTHONPATH": str(workspace), "PYTHONDONTWRITEBYTECODE": "1",
                         "PYTHONPYCACHEPREFIX": str(Path(child_env["TMPDIR"]) / ("pycache-" + uuid4().hex))}
        timeout = params.get("timeout_ms", 300_000 if suite in {"maven", "gradle"} else 120_000) / 1000
        argv, sandbox_record = ["/bin/sh", "-c", " ".join(_quote(part) for part in command)], {}
        started_ns = time_ns()
        started = monotonic()
        captured, trailing = bytearray(), bytearray()
        daemon_res = None
        if self.sandbox is not None and self.sandbox.supports_daemon:
            def _on_test_chunk(chunk: bytes) -> None:
                room = MAX_CAPTURE_BYTES - len(captured)
                captured.extend(chunk[:room])
                if len(chunk) > room:
                    if not trailing:
                        trailing.extend(captured[-OUTPUT_TAIL_CHARS:])
                    trailing.extend(chunk[room:])
                    del trailing[:-OUTPUT_TAIL_CHARS]

            daemon_res = await self.sandbox.run_in_daemon(
                argv, workspace, owner=context.run_id,
                timeout_seconds=params.get("timeout_ms", 300_000 if suite in {"maven", "gradle"} else 120_000) / 1000,
                on_chunk=_on_test_chunk, signal=signal,
            )

        if daemon_res is not None:
            res, sandbox_record = daemon_res
            timed_out = res.timed_out or res.exit_code == 124
            returncode = res.exit_code
        else:
            if self.sandbox is not None:
                argv, sandbox_record = await self.sandbox.wrap(argv, workspace, owner=context.run_id,
                    timeout_seconds=params.get("timeout_ms", 300_000 if suite in {"maven", "gradle"} else 120_000) / 1000)
            started = monotonic()
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *argv, cwd=workspace, env=child_env,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True,
            ))
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                process = await spawn
                _terminate(process.pid)
                await process.communicate()
                if self.sandbox is not None:
                    await self.sandbox.finish_invocation(sandbox_record)
                raise

            async def capture():
                # Keep the first diagnostics and the actual final summary. Bound
                # the rolling tail independently of how long a noisy suite runs.
                while chunk := await process.stdout.read(8192):
                    room = MAX_CAPTURE_BYTES - len(captured)
                    captured.extend(chunk[:room])
                    if len(chunk) > room:
                        if not trailing:
                            trailing.extend(captured[-OUTPUT_TAIL_CHARS:])
                        trailing.extend(chunk[room:])
                        del trailing[:-OUTPUT_TAIL_CHARS]

            reader = asyncio.create_task(capture())
            waiter = asyncio.create_task(process.wait())
            timed_out = False
            aborted = False
            try:
                done, _ = await asyncio.wait({waiter, reader}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    timed_out = True
                    _terminate(process.pid)
                await asyncio.gather(waiter, reader, return_exceptions=timed_out)
            except BaseException:
                aborted = True
                _terminate(process.pid)
                await asyncio.gather(waiter, reader, return_exceptions=True)
                raise
            finally:
                _terminate(process.pid)
                if self.sandbox is not None:
                    await self.sandbox.finish_invocation(
                        sandbox_record, clean_exit=(not timed_out and not aborted and process.returncode == 0))

            timed_out = timed_out or (self.sandbox is not None and self.sandbox.settings.host_controller
                                       and process.returncode == 124)
            returncode = process.returncode
        if trailing:
            marker = b"\n[... output omitted ...]\n"
            captured[-(len(marker) + len(trailing)):] = marker + trailing
        output = captured.decode("utf-8", errors="replace")
        duration = (monotonic() - started) * 1000
        counts, failures = (summarize_unittest(output) if suite == "unittest"
                            else summarize_pytest(output) if suite == "pytest"
                            else (summarize_external(suite, output), []))
        if suite == "gradle" and not any(counts.values()) and not timed_out:
            counts = await asyncio.to_thread(gradle_report_counts, filesystem, started_ns)
        if not failures and (returncode != 0 or timed_out):
            # Unknown runner output: keep the tail, which holds the summary line.
            tail = [line for line in output.strip().splitlines() if line.strip()][-8:]
            failures = [{"name": "output", "message": line[:MAX_MESSAGE_CHARS]} for line in tail[-3:]]
        kept = failures[:params.get("max_failures", 5)]
        verdict = "timed out" if timed_out else ("passed" if returncode == 0 else "failed")
        # Exit zero alone cannot establish that a check actually ran.
        if verdict == "passed" and (counts.get("failed") or counts.get("errors")):
            verdict = "failed"
        elif verdict == "passed" and not counts.get("passed"):
            verdict = "inconclusive"
        header = [f"Suite: {suite} ({' '.join(command)})", f"Result: {verdict} (exit {returncode}) "
                                                          f"in {duration:.0f}ms"]
        if counts:
            header.append("Counts: " + ", ".join(f"{value} {name}" for name, value in counts.items()))
        if kept:
            header.append(f"Failures ({len(failures)} total, showing {len(kept)}):")
            for number, item in enumerate(kept, 1):
                loc = f" ({item['location']})" if item.get("location") else ""
                header.append(f"{number}. {item['name']}{loc} - {item['message']}")
                if item.get("traceback"):
                    header.extend(f"   {line}" for line in item["traceback"].splitlines())
        tail = output.strip()[-OUTPUT_TAIL_CHARS:] if returncode != 0 or timed_out else ""
        text = "\n".join(header) + ("\n--- output tail ---\n" + tail if tail else "")
        return AgentToolResult(
            content=[TextContent(text)], is_error=verdict in {"failed", "timed out"},
            outcome_unknown=timed_out,
            details={"suite": suite, "selection": params.get("selection", ""), "command": command, "exit_code": returncode,
                     "duration_ms": round(duration, 1), "counts": counts,
                     "failures": failures[:20], "timed_out": timed_out,
                     **({"boundary": sandbox_record} if sandbox_record else {}),
                     "output": output[-MAX_CAPTURE_BYTES:]},
        )


def _quote(part: str) -> str:
    return part if re.fullmatch(r"[A-Za-z0-9_./:=@+-]+", part) else "'" + part.replace("'", "'\\''") + "'"


def _terminate(pid: int) -> None:
    with suppress(ProcessLookupError):
        os.killpg(pid, signals.SIGKILL)
