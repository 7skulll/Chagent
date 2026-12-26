"""One-shot POSIX host commands, or a session that outlives the call; cwd is scoped."""

import asyncio
from contextlib import suppress
import os
import signal as signals
from time import monotonic

from chagent.domain.messages import JsonObject, TextContent
from chagent.tools.base import AgentTool, AgentToolResult, AgentToolUpdateCallback
from chagent.tools.context import ToolContext
from chagent.tools.processes import PAGE_CHARS, ProcessManager
from chagent.tools.sandbox import Sandbox
from chagent.tools.workspace import WorkspaceFS


class ExecCommandTool(AgentTool):
    def __init__(self, sandbox: Sandbox | None = None, processes: ProcessManager | None = None, *,
                 process_stdin: bool = True):
        self.sandbox = sandbox
        # Session processes are opt-in per call (``yield_time_ms``); without a
        # manager the one-shot behaviour is unchanged and a session request is
        # refused rather than silently downgraded.
        self.processes = processes
        self.process_stdin = process_stdin and not (sandbox is not None and not sandbox.settings.writable_workspace)
        confined = sandbox is not None and sandbox.enabled
        readonly = confined and not sandbox.settings.writable_workspace
        super().__init__(
            name="exec_command", label="Run command",
            description=(
                "Run one /bin/sh command inside the Chagent container. The command can access the "
                "container's network and mounted workspace; API keys and database credentials are "
                "not inherited. Output and exit status are reported. Pass yield_time_ms for a "
                "long-running process; process() reads or stops it within this run."
                if confined else
                "Run one /bin/sh command only when the container boundary is available."
            ),
            parameters={
                "type": "object", "properties": {
                    "cmd": {"type": "string", "minLength": 1, "maxLength": 32_768},
                    "workdir": {"type": "string", "minLength": 1},
                    # One-shot invocation budget; ignored when yielding, where
                    # CHAGENT_PROCESS_TIMEOUT bounds the whole process instead.
                    "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 120_000},
                    "yield_time_ms": {"type": "integer", "minimum": 100, "maximum": 30_000},
                    "max_output_chars": {"type": "integer", "minimum": 1, "maximum": 64_000},
                }, "required": ["cmd"], "additionalProperties": False,
            }, requires_workspace=True, requires_host_execution=True,
        )
        if not self.process_stdin and not readonly:
            self.description = (
                "Run a command in the container with access to the mounted workspace and network. "
                "Use yield_time_ms for a long command; process only reads output or stops it. "
                "Interactive stdin/EOF is disabled. Inspect output and exit status before reporting success."
            )

    def execution_timeout(self, params: JsonObject) -> float:
        return params.get("yield_time_ms", params.get("timeout_ms", 10_000)) / 1000 + 10

    async def execute(
        self, tool_call_id: str, params: JsonObject, signal: asyncio.Event | None = None,
        on_update: AgentToolUpdateCallback | None = None, *, context: ToolContext | None = None,
    ) -> AgentToolResult:
        if context is None:
            raise PermissionError("A session workspace is required")
        if signal is not None and signal.is_set():
            raise asyncio.CancelledError()
        filesystem = WorkspaceFS(context.workspace, expected_identity=context.workspace_identity)
        parts = filesystem.parts(params.get("workdir", "."))
        # Validate directory components without following symlinks.
        with filesystem.directory(parts):
            pass
        cwd = filesystem.root.joinpath(*parts)
        if self.sandbox is not None and self.sandbox.settings.host_controller and "yield_time_ms" in params:
            if not self.sandbox.supports_bg_processes:
                raise ValueError("Use site_start for a persistent website; container commands are one-shot")
            return await self._container_bg_session(params, context, filesystem.root, cwd)
        # The profile is built from the resolved root, which is what the kernel
        # matches on; a symlinked workspace (/tmp -> /private/tmp) would
        # otherwise produce a profile that denies even its own directory.
        argv, sandbox_record = ["/bin/sh", "-c", params["cmd"]], {}
        started = monotonic()
        if "yield_time_ms" not in params and self.sandbox is not None and self.sandbox.supports_daemon:
            output = bytearray()
            limit = params.get("max_output_chars", 1_048_576)
            truncated = False

            def _on_chunk(chunk: bytes) -> None:
                nonlocal truncated
                room = max(0, limit - len(output))
                output.extend(chunk[:room])
                truncated = truncated or len(chunk) > room
                if on_update is not None and room:
                    on_update(AgentToolResult(content=[TextContent(chunk[:room].decode("utf-8", errors="replace"))]))

            daemon_res = await self.sandbox.run_in_daemon(
                argv, filesystem.root, owner=context.run_id, workdir=cwd,
                timeout_seconds=params.get("timeout_ms", 10_000) / 1000,
                on_chunk=_on_chunk, signal=signal,
            )
            if daemon_res is not None:
                res, sandbox_record = daemon_res
                timed_out = res.timed_out or res.exit_code == 124
                text = output.decode("utf-8", errors="replace")
                if truncated:
                    text += "\n[Output truncated]"
                if timed_out:
                    text += "\n[Command timed out; process group terminated]"
                details = {
                    "output": text, "exit_code": res.exit_code,
                    "wall_time_seconds": monotonic() - started, "workdir": str(cwd),
                    "truncated": truncated, "timed_out": timed_out,
                    **({"boundary": sandbox_record} if sandbox_record else {}),
                }
                return AgentToolResult(
                    content=[TextContent(f"Exit code: {res.exit_code}\n{text}")], details=details,
                    is_error=timed_out or res.exit_code != 0, outcome_unknown=timed_out,
                )

        if self.sandbox is not None:
            argv, sandbox_record = await self.sandbox.wrap(argv, filesystem.root, owner=context.run_id,
                                                           workdir=cwd,
                                                           timeout_seconds=params.get("timeout_ms", 10000) / 1000)
        child_env = self.sandbox.environment(filesystem.root, owner=context.run_id) if self.sandbox is not None else None
        started = monotonic()
        if "yield_time_ms" in params:
            return await self._session(params, context, cwd, argv, sandbox_record, started, child_env)

        # Shield spawn so cancellation cannot lose a successfully started child.
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=child_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        ))
        try:
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            process = await spawn
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signals.SIGKILL)
            await process.communicate()
            if self.sandbox is not None:
                await self.sandbox.finish_invocation(sandbox_record)
            raise

        output = bytearray()
        limit = params.get("max_output_chars", 1_048_576)
        # A byte cap is also a conservative bound on the decoded character count.
        truncated = False

        async def capture():
            nonlocal truncated
            while chunk := await process.stdout.read(4096):
                room = max(0, limit - len(output))
                output.extend(chunk[:room])
                truncated = truncated or len(chunk) > room
                if on_update is not None and room:
                    on_update(AgentToolResult(content=[TextContent(chunk[:room].decode("utf-8", errors="replace"))]))

        waiter = asyncio.create_task(process.wait())
        reader = asyncio.create_task(capture())
        complete = asyncio.gather(waiter, reader)
        timed_out = False
        aborted = False
        cancellation = asyncio.create_task(signal.wait()) if signal is not None else None
        try:
            if cancellation is None:
                await asyncio.wait_for(asyncio.shield(complete), params.get("timeout_ms", 10_000) / 1000)
            else:
                done, _ = await asyncio.wait(
                    {complete, cancellation}, timeout=params.get("timeout_ms", 10_000) / 1000,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancellation in done:
                    raise asyncio.CancelledError()
                if complete not in done:
                    raise TimeoutError()
                await complete
        except TimeoutError:
            timed_out = True
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signals.SIGKILL)
            await complete
        except BaseException:
            aborted = True
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signals.SIGKILL)
            await asyncio.gather(waiter, reader, return_exceptions=True)
            raise
        finally:
            # This is a one-shot tool; descendants must not outlive the invocation.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signals.SIGKILL)
            if cancellation is not None:
                cancellation.cancel()
                with suppress(asyncio.CancelledError):
                    await cancellation
            if self.sandbox is not None:
                await self.sandbox.finish_invocation(
                    sandbox_record, clean_exit=(not timed_out and not aborted and process.returncode == 0))
        timed_out = timed_out or (self.sandbox is not None and self.sandbox.settings.host_controller
                                   and process.returncode == 124)
        text = output.decode("utf-8", errors="replace")
        if truncated:
            text += "\n[Output truncated]"
        if timed_out:
            text += "\n[Command timed out; process group terminated]"
        details = {
            "output": text, "exit_code": process.returncode,
            "wall_time_seconds": monotonic() - started, "workdir": str(cwd),
            "truncated": truncated, "timed_out": timed_out,
            **({"boundary": sandbox_record} if sandbox_record else {}),
        }
        return AgentToolResult(
            content=[TextContent(f"Exit code: {process.returncode}\n{text}")], details=details,
            is_error=timed_out or process.returncode != 0, outcome_unknown=timed_out,
        )

    async def _session(self, params, context, cwd, argv, sandbox_record, started, child_env) -> AgentToolResult:
        """Start the command and return once ``yield_time_ms`` has passed.

        The child is owned by the run, not by this invocation: leaving it alive
        is the whole point, so nothing here kills the process group. Cancellation
        of this call therefore only stops the wait; run end reclaims the child.
        """
        if self.processes is None:
            raise ValueError("Session processes are unavailable: no process manager is configured")
        if context.run_id is None:
            raise PermissionError("Session processes belong to a run")
        record = await self.processes.start(
            run_id=context.run_id, command=params["cmd"], cwd=cwd, argv=argv,
            sandbox=sandbox_record, env=child_env, window_chars=params.get("max_output_chars"),
        )
        with suppress(TimeoutError):
            await asyncio.wait_for(record.finished.wait(), params["yield_time_ms"] / 1000)
        text, missed = record.page(0)
        truncated = len(text) > PAGE_CHARS
        shown = text[:PAGE_CHARS]
        # Where the shown page starts: the window's front when output was
        # already dropped, otherwise zero. The model passes it back as ``since``.
        offset = record.cursor - len(text) if text else record.window_start
        next_cursor = offset + len(shown)
        details = {
            **record.snapshot(), "output": shown, "truncated": truncated,
            "wall_time_seconds": monotonic() - started, "workdir": str(cwd),
            **({"boundary": sandbox_record} if sandbox_record else {}),
        }
        gap = f"[Output before cursor {missed} was dropped]\n" if missed is not None else ""
        if record.running:
            head = (f"Running in background: process_id={record.id}\n"
                    f"Yielded after {params['yield_time_ms']}ms; the process keeps running.\n"
                    f"Next: process(action='read', process_id='{record.id}', since={next_cursor}, "
                    "wait_ms=30000) to collect more output.\n"
                    + ("Interactive stdin is disabled.\n" if not self.process_stdin else "Use action='write' to send stdin.\n"))
            return AgentToolResult(content=[TextContent(head + gap + shown)],
                                   details=details)
        if not truncated:
            # Fully read already: keeping it would only count against the cap.
            self.processes.forget(record)
        head = f"Exit code: {record.exit_code}\n"
        if record.timed_out:
            head += "[Wall clock expired; process group terminated]\n"
        if truncated:
            # Kept alive only so the rest is reachable; a forgotten record would
            # leave the model holding an id that can never be used.
            head += (f"[{len(shown)} characters shown; read the rest with "
                     f"process(action='read', process_id='{record.id}', since={next_cursor})]\n")
        return AgentToolResult(
            content=[TextContent(head + gap + shown)], details=details,
            is_error=record.timed_out or record.exit_code != 0,
        )

    async def _container_bg_session(self, params, context: ToolContext, root, cwd) -> AgentToolResult:
        """Start a run-scoped temporary background process in the workspace container daemon."""
        if context.run_id is None:
            raise PermissionError("Session processes belong to a run")
        started = monotonic()
        argv = ["/bin/sh", "-c", params["cmd"]]
        process_id, sandbox_record = await self.sandbox.start_bg_in_daemon(
            argv, root, owner=context.run_id, command=params["cmd"], workdir=cwd,
            max_output_bytes=params.get("max_output_chars", 1_048_576),
        )
        res, meta = await self.sandbox.read_bg_in_daemon(
            process_id, context.run_id, since=0, wait_ms=params["yield_time_ms"],
        )
        shown = res.output[:PAGE_CHARS]
        truncated = len(res.output) > PAGE_CHARS
        next_cursor = res.next_cursor if not truncated else (res.window_start + len(shown.encode("utf-8")))
        details = {
            "process_id": process_id, "command": params["cmd"], "cwd": str(cwd),
            "running": res.running, "exit_code": res.exit_code,
            "cursor": res.cursor, "dropped": res.dropped,
            "elapsed_seconds": round(monotonic() - started, 3),
            "timed_out": res.timed_out, "stopped": res.stopped,
            "output": shown, "truncated": truncated,
            "wall_time_seconds": monotonic() - started, "workdir": str(cwd),
            **({"boundary": sandbox_record} if sandbox_record else {}),
        }
        gap = f"[Output before cursor {res.missed} was dropped]\n" if res.missed is not None else ""
        if res.running:
            head = (
                f"Running in container background: process_id={process_id}\n"
                f"Yielded after {params['yield_time_ms']}ms; the process keeps running until stopped or run end.\n"
                f"Next: process(action='read', process_id='{process_id}', since={next_cursor}, wait_ms=30000) "
                "or process(action='stop', process_id='" + process_id + "').\n"
                "Interactive stdin is disabled.\n"
            )
            return AgentToolResult(content=[TextContent(head + gap + shown)], details=details)
        head = f"Exit code: {res.exit_code}\n"
        if res.timed_out:
            head += "[Wall clock expired; process group terminated]\n"
        return AgentToolResult(
            content=[TextContent(head + gap + shown)], details=details,
            is_error=res.timed_out or (res.exit_code is not None and res.exit_code != 0),
        )

