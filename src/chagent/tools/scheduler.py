"""Bounded tool batches with exclusive barriers and ordered committed results."""

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
from time import monotonic_ns, time_ns
from uuid import UUID

from chagent.domain.messages import TextContent, ToolCall, ToolResultMessage
from chagent.domain.runs import StoredMessage
from chagent.storage.repositories import RunRepository
from chagent.tools.base import AgentToolResult
from chagent.tools.context import ToolContext
from chagent.tools.approvals import STALE, ApprovalBroker
from chagent.tools.gate import HumanGate, ToolGate, WriteGate
from chagent.tools.retry import UNKNOWN_OUTCOME_NOTE, annotate as annotate_failure
from chagent.tools.executor import ToolExecutor
from chagent.tools.policy import ApprovalPolicy
from chagent.tools.progress import ProgressGuard, Decision
from chagent.tools.workspace import WorkspaceFS


def _path_write_locks_enabled() -> bool:
    raw = os.environ.get("CHAGENT_PATH_WRITE_LOCKS", "true").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _batch_tool_commits_enabled() -> bool:
    raw = os.environ.get("CHAGENT_BATCH_TOOL_COMMITS", "true").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _write_lock_targets(call: ToolCall, tool, workspace: Path) -> tuple[str, ...] | None:
    """Return sorted canonical relative paths for a non-host mutating tool, or None for exclusive."""
    if tool is None or not tool.mutates_workspace or tool.requires_host_execution:
        return None
    args = call.arguments if isinstance(call.arguments, dict) else {}
    raw_paths: list[str] = []
    if call.name == "apply_patch":
        patch_text = args.get("patch")
        if not isinstance(patch_text, str) or not patch_text.strip():
            return None
        from chagent.tools.patch import DEV_NULL, PatchError, _normalize, parse_patch
        try:
            sections = parse_patch(patch_text)
            for section in sections:
                if section.old_path != DEV_NULL:
                    raw_paths.append(_normalize(section.old_path))
                if section.new_path != DEV_NULL:
                    raw_paths.append(_normalize(section.new_path))
        except PatchError:
            return None
    else:
        path = args.get("path")
        if isinstance(path, str) and path.strip():
            raw_paths.append(path)
    if not raw_paths:
        return None
    fs = WorkspaceFS(workspace)
    canonical: set[str] = set()
    for raw in raw_paths:
        try:
            parts = fs.parts(raw)
        except (ValueError, PermissionError, OSError):
            return None
        if not parts:
            return None
        canonical.add("/".join(parts))
    return tuple(sorted(canonical))


class _PathLockTable:
    """Deadlock-free lexicographical per-path async locks within one workspace."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._refs: dict[str, int] = {}

    @asynccontextmanager
    async def hold(self, paths: tuple[str, ...]):
        ordered = sorted(set(paths))
        for path in ordered:
            self._refs[path] = self._refs.get(path, 0) + 1
            self._locks.setdefault(path, asyncio.Lock())
        try:
            async with AsyncExitStack() as stack:
                for path in ordered:
                    await stack.enter_async_context(self._locks[path])
                yield
        finally:
            for path in ordered:
                remaining = self._refs.get(path, 1) - 1
                if remaining <= 0:
                    self._refs.pop(path, None)
                    self._locks.pop(path, None)
                else:
                    self._refs[path] = remaining


@dataclass(slots=True)
class ToolBatchResult:
    results: list[AgentToolResult]
    messages: list[ToolResultMessage]
    # A refused repeat means the attempt is going in circles; the runner ends
    # the run with ``repeated_tool_call`` instead of continuing to max_turns.
    stalled: bool = False


@dataclass(frozen=True, slots=True)
class Grant:
    """An approval the page already gave, and what the user said with it."""

    approval_id: UUID
    note: str = ""


@dataclass(slots=True)
class ToolOutcome:
    result: AgentToolResult
    message: ToolResultMessage


class StreamPrefetcher:
    """Speculatively execute a leading prefix of read-only parallel tool calls during streaming.

    Stops at the first non-parallel, mutating, host-exec, or approval-gated call.
    Unused or aborted prefetched tasks are always cancelled and awaited so no
    background work leaks past a truncated stream or cancelled run.
    """

    def __init__(
        self,
        scheduler: "ToolScheduler",
        *,
        context: ToolContext,
        executor: ToolExecutor,
        translate_workspace: bool = True,
    ):
        self.scheduler = scheduler
        self.context = context
        self.executor = executor
        self.translate_workspace = translate_workspace
        self.signal = asyncio.Event()
        self.tasks: dict[str, tuple[ToolCall, asyncio.Task[tuple[AgentToolResult, int]]]] = {}
        self.open = True
        self._closed = False

    def _eligible(self, call: ToolCall) -> bool:
        if not call.id or call.id in self.tasks:
            return False
        if call.arguments_error or not isinstance(call.arguments, dict):
            return False
        tool = self.executor.registry.get(call.name)
        if tool is None:
            return False
        if tool.execution_mode != "parallel" or tool.mutates_workspace or tool.requires_host_execution:
            return False
        if self.scheduler.gates is not None:
            if self.scheduler.gates:
                return False
        elif self.scheduler.policy.requires_approval(
            call.name, call.arguments, sandbox=self.scheduler.sandbox_mode
        ):
            return False
        return True

    def maybe_start(self, call: ToolCall) -> bool:
        if not self.open or self._closed:
            return False
        if not self._eligible(call):
            self.open = False
            return False
        if self.translate_workspace:
            from chagent.models.outbound import invocation_to_host
            args = invocation_to_host(call.arguments, self.context.workspace)
        else:
            args = dict(call.arguments)
        host_call = replace(call, arguments=args)

        async def _run() -> tuple[AgentToolResult, int]:
            started = monotonic_ns()
            async with self.scheduler._workspace_gate(self.context.workspace, parallel=True):
                async with self.scheduler._slots:
                    if self.signal.is_set():
                        raise asyncio.CancelledError()
                    result = await self.executor.execute(
                        host_call, context=self.context, signal=self.signal
                    )
            return result, (monotonic_ns() - started) // 1_000_000

        self.tasks[call.id] = (host_call, asyncio.create_task(_run(), name=f"tool-prefetch-{call.id}"))
        return True

    async def pop_matching(self, call: ToolCall) -> asyncio.Task[tuple[AgentToolResult, int]] | None:
        entry = self.tasks.pop(call.id, None)
        if entry is None:
            return None
        prefetched_call, task = entry
        if (
            prefetched_call.name == call.name
            and prefetched_call.arguments == call.arguments
            and prefetched_call.arguments_error == call.arguments_error
        ):
            return task
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return None

    async def discard(self, call_id: str) -> None:
        entry = self.tasks.pop(call_id, None)
        if entry is not None:
            _, task = entry
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def cancel(self) -> None:
        self._closed = True
        self.open = False
        self.signal.set()
        entries = list(self.tasks.values())
        self.tasks.clear()
        tasks = [task for _, task in entries]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class _ToolProgress:
    """Keep only the latest preview. Silent tools need no queue or reporter task."""

    def __init__(self, runs: RunRepository, run_id: UUID, call: ToolCall,
                 failure: asyncio.Future, signal: asyncio.Event):
        self.runs, self.run_id, self.call = runs, run_id, call
        self.failure, self.signal = failure, signal
        self.updates: asyncio.Queue[str | None] | None = None
        self.reporter: asyncio.Task | None = None
        self.accepting = True

    def publish(self, partial: AgentToolResult) -> None:
        if not self.accepting:
            return
        preview = "\n".join(getattr(block, "text", "")[:2048] for block in partial.content[:4])[:2048]
        if self.updates is None:
            self.updates = asyncio.Queue(maxsize=1)
            self.reporter = asyncio.create_task(self._report(self.updates), name=f"tool-progress-{self.call.id}")
            self.reporter.add_done_callback(self._failed)
        if self.updates.full():
            self.updates.get_nowait()
        self.updates.put_nowait(preview)

    async def _report(self, updates: asyncio.Queue[str | None]) -> None:
        while (preview := await updates.get()) is not None:
            await self.runs.event(self.run_id, "tool_progress", {
                "tool_call_id": self.call.id, "name": self.call.name, "text": preview})

    def _failed(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            error = task.exception()
            if error is not None and not self.failure.done() and not self.signal.is_set():
                self.failure.set_result(error)

    async def drain(self) -> None:
        self.accepting = False
        if self.reporter is not None and self.updates is not None:
            if not self.reporter.done():
                await self.updates.put(None)
            await self.reporter

    async def close(self) -> None:
        self.accepting = False
        if self.reporter is not None:
            if not self.reporter.done():
                self.reporter.cancel()
            await asyncio.gather(self.reporter, return_exceptions=True)


class _WorkspaceGate:
    """Writer-preferring gate shared by batches using the same workspace."""

    def __init__(self):
        self.condition = asyncio.Condition()
        self.readers = self.waiting_writers = self.users = 0
        self.writer = False

    @asynccontextmanager
    async def hold(self, parallel):
        async with self.condition:
            if parallel:
                await self.condition.wait_for(lambda: not self.writer and not self.waiting_writers)
                self.readers += 1
            else:
                self.waiting_writers += 1
                try:
                    await self.condition.wait_for(lambda: not self.writer and not self.readers)
                    self.writer = True
                finally:
                    self.waiting_writers -= 1
                    self.condition.notify_all()
        try:
            yield
        finally:
            async with self.condition:
                if parallel:
                    self.readers -= 1
                else:
                    self.writer = False
                self.condition.notify_all()


class ToolScheduler:
    def __init__(self, runs: RunRepository, *, max_concurrency: int = 4,
                 progress: ProgressGuard | None = None,
                 policy: ApprovalPolicy | None = None,
                 approvals: ApprovalBroker | None = None,
                 sandbox_mode: str = "off", gates: tuple[ToolGate, ...] | None = None):
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not 1 <= max_concurrency <= 32:
            raise ValueError("Tool concurrency must be an integer between 1 and 32")
        self.runs, self.max_concurrency = runs, max_concurrency
        self.progress = progress if progress is not None else ProgressGuard()
        # Approvals are asked before execution resources are taken; see _ask.
        self.policy = policy if policy is not None else ApprovalPolicy()
        self.approvals = approvals
        self.sandbox_mode = sandbox_mode
        self.gates = gates
        # Shared across concurrent sessions owned by this runner.
        self._slots = asyncio.Semaphore(max_concurrency)
        self._gates: dict[Path, _WorkspaceGate] = {}
        self._path_locks: dict[Path, _PathLockTable] = {}

    def release(self, run_id: UUID) -> None:
        self.progress.release(run_id)

    @asynccontextmanager
    async def _workspace_gate(self, workspace_path: Path, *, parallel: bool):
        workspace = workspace_path.resolve()
        gate = self._gates.setdefault(workspace, _WorkspaceGate())
        gate.users += 1
        try:
            async with gate.hold(parallel):
                yield
        finally:
            gate.users -= 1
            if not gate.users:
                del self._gates[workspace]

    def default_gates(self) -> tuple[ToolGate, ...]:
        """The questions a run asks when approvals are on.

        Commands and workspace writes answer different questions, so they stay
        two gates: a shape may allow one and still want the other. ``never``
        asks neither, which is what keeps an upgrade from blocking existing runs.
        """
        if self.sandbox_mode == "managed-container":
            # Native commands need a page approval no matter what the policy
            # says, so HumanGate is always here. The write half is not optional
            # either: file tools in this profile edit the user's real directory
            # through the workspace mount, so an overwrite reaches the host with
            # no command in between — exactly the hole WriteGate exists for.
            gates = [HumanGate(self.policy, self.approvals, self.sandbox_mode)]
            if self.policy.mode != "never":
                gates.append(WriteGate(self.policy, self.approvals))
            return tuple(gates)
        if self.policy.mode == "never":
            return ()
        return (HumanGate(self.policy, self.approvals, self.sandbox_mode),
                WriteGate(self.policy, self.approvals))

    async def cancel_approvals(self, run_id: UUID) -> None:
        if self.approvals is not None:
            await self.approvals.cancel(run_id)

    def _groups(self, calls, executor, workspace: Path | None = None):
        path_locks = _path_write_locks_enabled() and workspace is not None
        groups: list[tuple[str, list[int], dict[int, tuple[str, ...]]]] = []
        for index, call in enumerate(calls):
            tool = executor.registry.get(call.name)
            is_parallel_read = (
                tool is not None
                and tool.execution_mode == "parallel"
                and not tool.mutates_workspace
                and not tool.requires_host_execution
            )
            if is_parallel_read:
                if groups and groups[-1][0] == "parallel_read":
                    groups[-1][1].append(index)
                else:
                    groups.append(("parallel_read", [index], {}))
                continue
            targets = _write_lock_targets(call, tool, workspace) if path_locks else None
            if targets is not None:
                if groups and groups[-1][0] == "parallel_write":
                    groups[-1][1].append(index)
                    groups[-1][2][index] = targets
                else:
                    groups.append(("parallel_write", [index], {index: targets}))
                continue
            groups.append(("exclusive", [index], {}))
        return groups

    async def execute_batch(self, calls: list[ToolCall], *, context: ToolContext, model_call_id: UUID,
                            executor: ToolExecutor,
                            on_committed: Callable[[StoredMessage], None],
                            budget=None,
                            prefetched: StreamPrefetcher | None = None) -> ToolBatchResult:
        if context.run_id is None or context.session_id is None:
            if prefetched is not None:
                await prefetched.cancel()
            raise ValueError("Tool batches require a run and session")
        try:
            identities = await self.runs.queue_tool_calls(context.run_id, model_call_id, calls)
            attempts = await self.runs.call_attempts(identities)
        except BaseException:
            if prefetched is not None:
                await prefetched.cancel()
            raise
        signal = asyncio.Event()
        outcomes: dict[int, ToolOutcome] = {}
        committed: dict[int, StoredMessage] = {}
        attempted: set[int] = set()
        stalled = False
        workers: list[asyncio.Task] = []
        commit_task = None
        failure = asyncio.get_running_loop().create_future()
        batch_commits = _batch_tool_commits_enabled() and hasattr(self.runs, "save_tool_results_batch")

        async def commit(index):
            outcome = outcomes[index]
            attempted.add(index)
            record = await self.runs.save_tool_result(context.run_id, context.session_id, identities[index],
                                                      outcome.result, outcome.message)
            on_committed(record)
            committed[index] = record

        async def commit_chunk(chunk: list[int]):
            if len(chunk) == 1 or not batch_commits:
                for index in chunk:
                    await commit(index)
                return
            for index in chunk:
                attempted.add(index)
            items = [
                (identities[index], outcomes[index].result, outcomes[index].message)
                for index in chunk
            ]
            records = await self.runs.save_tool_results_batch(context.run_id, context.session_id, items)
            for index, record in zip(chunk, records):
                on_committed(record)
                committed[index] = record

        async def wait_ready(ready):
            await asyncio.wait({ready, failure}, return_when=asyncio.FIRST_COMPLETED)
            if failure.done():
                raise failure.result()

        async def finish_outcome(index: int, result: AgentToolResult, duration_ms: int) -> None:
            call = calls[index]
            result = with_failure(result, attempts.get(identities[index]))
            grant = grants.get(index)
            if grant is not None:
                # The page answered before this call could run, and the
                # result is the model's only record of that answer.
                result = with_approval(result, grant, call.name)
            self.progress.completed(context.run_id, call, executor.registry.get(call.name), result)
            outcomes[index] = ToolOutcome(result, ToolResultMessage(
                tool_call_id=call.id, tool_name=call.name, content=result.content,
                is_error=result.is_error, timestamp=time_ns() // 1_000_000,
                details=result.details, usage=result.usage,
                duration_ms=duration_ms))

        async def execute_one(index, *, shield_write: bool = False):
            call = calls[index]
            progress = _ToolProgress(self.runs, context.run_id, call, failure, signal)
            started = monotonic_ns()
            # Waiting for a command is not the run spending its thinking budget.
            # A verified Maven build alone can outlast a short run ceiling, and
            # every tool keeps its own timeout, so pausing here cannot leave a
            # run waiting without a bound. Counted by ``RunBudget`` because a
            # parallel batch pauses once per running tool.
            if budget is not None:
                budget.pause()
            try:
                if shield_write:
                    exec_task = asyncio.create_task(
                        executor.execute(call, context=context, signal=signal, on_update=progress.publish)
                    )
                    try:
                        result = await asyncio.shield(exec_task)
                    except asyncio.CancelledError:
                        # Drain in-flight write before releasing path/workspace locks.
                        try:
                            result = await exec_task
                            await finish_outcome(index, result, (monotonic_ns() - started) // 1_000_000)
                        except BaseException:
                            pass
                        raise
                else:
                    result = await executor.execute(call, context=context, signal=signal, on_update=progress.publish)
                await finish_outcome(index, result, (monotonic_ns() - started) // 1_000_000)
                await progress.drain()
            finally:
                if budget is not None:
                    budget.resume()
                await progress.close()

        async def consume_prefetched(index: int, task: asyncio.Task[tuple[AgentToolResult, int]]) -> None:
            if budget is not None:
                budget.pause()
            try:
                result, duration_ms = await task
                await finish_outcome(index, result, duration_ms)
            finally:
                if budget is not None:
                    budget.resume()

        async def run_group(mode: str, indices: list[int], target_map: dict[int, tuple[str, ...]]):
            nonlocal workers, commit_task
            is_parallel_read = mode == "parallel_read"
            is_parallel_write = mode == "parallel_write"
            width = min(self.max_concurrency, len(indices)) if (is_parallel_read or is_parallel_write) else 1
            iterator = iter(indices)
            ready = {index: asyncio.get_running_loop().create_future() for index in indices}
            # Preserve call_index order for overlapping target paths within one write group.
            done_events = {index: asyncio.Event() for index in indices} if is_parallel_write else {}
            deps: dict[int, list[asyncio.Event]] = {}
            if is_parallel_write:
                last_for_path: dict[str, asyncio.Event] = {}
                for idx in indices:
                    targets = target_map[idx]
                    seen_ev: set[int] = set()
                    idx_deps: list[asyncio.Event] = []
                    for path in targets:
                        prev = last_for_path.get(path)
                        if prev is not None and id(prev) not in seen_ev:
                            seen_ev.add(id(prev))
                            idx_deps.append(prev)
                        last_for_path[path] = done_events[idx]
                    deps[idx] = idx_deps
            # At most width executed-but-uncommitted outcomes: a slow first
            # result cannot cause unbounded buffering behind it.
            window = asyncio.Semaphore(width)

            async def worker():
                nonlocal stalled
                try:
                    for index in iterator:
                        await window.acquire()
                        try:
                            if signal.is_set():
                                return
                            if is_parallel_write and deps.get(index):
                                for dep in deps[index]:
                                    if signal.is_set():
                                        return
                                    await dep.wait()
                                if signal.is_set():
                                    return
                            call = calls[index]
                            prefetched_task = (
                                await prefetched.pop_matching(call)
                                if (prefetched is not None and is_parallel_read)
                                else None
                            )
                            if index in refused:
                                if prefetched_task is not None:
                                    if not prefetched_task.done():
                                        prefetched_task.cancel()
                                    await asyncio.gather(prefetched_task, return_exceptions=True)
                                # No slot needed for a decision already made; the
                                # refusal is committed like any other tool error.
                                outcomes[index] = refused_outcome(call, refused[index])
                                ready[index].set_result(None)
                                continue
                            granted = grants.get(index)
                            if granted is not None:
                                spent = await self.approvals.consume(
                                    granted.approval_id, run_id=context.run_id, tool_record_id=identities[index],
                                    tool_name=call.name,
                                    arguments=call.arguments, cwd=str(context.workspace))
                                if not spent:
                                    if prefetched_task is not None:
                                        if not prefetched_task.done():
                                            prefetched_task.cancel()
                                        await asyncio.gather(prefetched_task, return_exceptions=True)
                                    outcomes[index] = refused_outcome(
                                        call, approval_result(STALE, granted.approval_id, "stale"))
                                    ready[index].set_result(None)
                                    continue
                            decision: Decision = self.progress.check(
                                context.run_id, call, executor.registry.get(call.name))
                            if not decision.execute:
                                if prefetched_task is not None:
                                    if not prefetched_task.done():
                                        prefetched_task.cancel()
                                    await asyncio.gather(prefetched_task, return_exceptions=True)
                                # Never executed: no tool_started event, and the
                                # result is committed through the same path as a
                                # normal tool error so the transcript stays whole.
                                stalled = stalled or decision.stop
                                outcomes[index] = ToolOutcome(decision.result, ToolResultMessage(
                                    tool_call_id=call.id, tool_name=call.name,
                                    content=decision.result.content, is_error=True,
                                    timestamp=time_ns() // 1_000_000, details=decision.result.details))
                                ready[index].set_result(None)
                                continue
                            if prefetched_task is not None:
                                # Prefetched task already acquired its own slot & read gate.
                                try:
                                    await self.runs.start_tool_call(context.run_id, model_call_id, call,
                                                                    record_id=identities[index])
                                    await consume_prefetched(index, prefetched_task)
                                except BaseException:
                                    if not prefetched_task.done():
                                        prefetched_task.cancel()
                                    await asyncio.gather(prefetched_task, return_exceptions=True)
                                    raise
                                ready[index].set_result(None)
                            elif is_parallel_write:
                                async with path_table.hold(target_map[index]):
                                    async with self._slots:
                                        if signal.is_set():
                                            return
                                        await self.runs.start_tool_call(context.run_id, model_call_id, call,
                                                                        record_id=identities[index])
                                        await execute_one(index, shield_write=True)
                                        ready[index].set_result(None)
                            else:
                                async with self._slots:
                                    if signal.is_set():
                                        return
                                    await self.runs.start_tool_call(context.run_id, model_call_id, call,
                                                                    record_id=identities[index])
                                    tool = executor.registry.get(call.name)
                                    await execute_one(
                                        index,
                                        shield_write=_write_lock_targets(call, tool, workspace) is not None,
                                    )
                                    ready[index].set_result(None)
                        finally:
                            if is_parallel_write:
                                done_events[index].set()
                except BaseException as error:
                    if not failure.done() and not signal.is_set():
                        failure.set_result(error)

            workers = [asyncio.create_task(worker(), name=f"tool-worker-{context.run_id}-{i}") for i in range(width)]
            try:
                pos = 0
                while pos < len(indices):
                    await wait_ready(ready[indices[pos]])
                    chunk = [indices[pos]]
                    pos += 1
                    if batch_commits:
                        while pos < len(indices) and ready[indices[pos]].done():
                            chunk.append(indices[pos])
                            pos += 1
                    # Shield only persistence, not execution. Cancellation waits
                    # for this commit's outcome before attempting cleanup.
                    commit_task = asyncio.create_task(commit_chunk(chunk))
                    await asyncio.shield(commit_task)
                    commit_task = None
                    for _ in chunk:
                        window.release()
                await asyncio.gather(*workers)
                workers = []
            except BaseException:
                signal.set()
                if prefetched is not None:
                    prefetched.signal.set()
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                if commit_task is not None:
                    await asyncio.gather(commit_task, return_exceptions=True)
                # Preserve known finished work even if an earlier call was cancelled.
                # Never re-execute a tool or retry an uncertain persistence attempt.
                remaining = sorted(outcomes.keys() - attempted)
                if remaining:
                    try:
                        await commit_chunk(remaining)
                    except Exception:
                        # Fall back to single commits or leave running rows as unknown in finish().
                        for index in sorted(outcomes.keys() - attempted):
                            try:
                                await commit(index)
                            except Exception:
                                break
                raise

        workspace = context.workspace.resolve()
        gate = self._gates.setdefault(workspace, _WorkspaceGate())
        path_table = self._path_locks.setdefault(workspace, _PathLockTable())
        gate.users += 1
        try:
            # Writes are asked once per model turn, before any group runs: three
            # sequential `write_file` calls are one card, not three. The `asked`
            # set keeps `_ask` from opening a second question for them.
            batch_refused, batch_grants = await self._ask_writes(
                calls, context, identities, signal, budget, attempts=attempts)
            asked: set[int] = set(batch_refused) | set(batch_grants)
            groups = self._groups(calls, executor, workspace)
            if prefetched is not None:
                # Only the leading parallel read group may consume prefetched read-only tasks.
                leading_ids = (
                    {calls[i].id for i in groups[0][1]}
                    if groups and groups[0][0] == "parallel_read"
                    else set()
                )
                for call_id in list(prefetched.tasks):
                    if call_id not in leading_ids:
                        await prefetched.discard(call_id)
            for mode, indices, target_map in groups:
                is_parallel_read = mode == "parallel_read"
                if not is_parallel_read and prefetched is not None:
                    # Release any lingering reader tasks before requesting an exclusive gate.
                    await prefetched.cancel()
                # Questions are asked before a slot, the workspace gate or an
                # execution slot is taken, so an unanswered one blocks only this run.
                refused, grants = await self._ask(calls, indices, context, executor, identities,
                                                  signal, budget, skip=asked, attempts=attempts)
                refused = {**batch_refused, **refused}
                grants = {**batch_grants, **grants}
                async with gate.hold(is_parallel_read):
                    # Cleanup must finish while still holding the gate: cancelled
                    # read threads may still be accessing this workspace.
                    await run_group(mode, indices, target_map)
        finally:
            if prefetched is not None:
                await prefetched.cancel()
            gate.users -= 1
            if not gate.users:
                del self._gates[workspace]
                self._path_locks.pop(workspace, None)

        return ToolBatchResult([outcomes[i].result for i in range(len(calls))],
                               [committed[i].message for i in range(len(calls))], stalled)

    async def _ask(self, calls, indices, context, executor, identities, signal, budget,
                   skip=frozenset(), attempts: dict | None = None):
        """Run optional gates before taking execution resources.

        ``attempts`` maps a tool record to this invocation's attempt number; it is
        carried into the refusal so the model can tell a first try from a retry.
        """
        attempts = attempts or {}
        refused: dict[int, object] = {}
        grants: dict[int, Grant] = {}
        gates = self.gates if self.gates is not None else self.default_gates()
        for index in indices:
            if index in skip:
                # Already answered by the write batch; asking again would be a
                # second question for one decision.
                continue
            call = calls[index]
            for gate in gates:
                try:
                    decision = await gate.check(call, context=context, tool_record_id=identities[index],
                                                signal=signal, budget=budget)
                except Exception as error:
                    refused[index] = approval_result("Tool gate is unavailable; the tool was not executed.",
                                                     None, "unavailable")
                    await self.runs.event(context.run_id, "tool_call_refused", {
                        "tool_call_id": call.id, "name": call.name,
                        "gate": gate.name, "reason": "unavailable",
                        "error_type": type(error).__name__,
                    })
                    break
                if not decision.allow:
                    refused[index] = approval_result(decision.reason, decision.approval_id,
                                                     decision.code, attempt=attempts.get(identities[index]))
                    break
                if decision.approval_id is not None:
                    grants[index] = Grant(decision.approval_id, decision.note)
        return refused, grants


    async def _ask_writes(self, calls, context, identities, signal, budget, attempts: dict | None = None):
        """One page question for every write this model turn wants to make.

        The batch spans the whole turn rather than one parallel group: writes are
        sequential, so a per-group batch would still show three cards. Each call
        keeps its own approval row, fingerprint and single-use consumption; only
        the decision is shared.
        """
        attempts = attempts or {}
        refused: dict[int, object] = {}
        grants: dict[int, Grant] = {}
        gates = self.gates if self.gates is not None else self.default_gates()
        gate = next((item for item in gates if isinstance(item, WriteGate)), None)
        if gate is None or self.approvals is None:
            return refused, grants
        items: list[dict] = []
        indexes: list[int] = []
        for index, call in enumerate(calls):
            intent = gate.intent(call, context)
            if intent is None:
                continue
            items.append({"tool_record_id": identities[index], "tool_name": call.name,
                          "arguments": call.arguments, "cwd": str(context.workspace),
                          "subject": intent.subject})
            indexes.append(index)
        if not items:
            return refused, grants
        try:
            outcomes = await self.approvals.request_batch(
                run_id=context.run_id, items=items, signal=signal, budget=budget)
        except Exception as error:
            for index, call in zip(indexes, (calls[i] for i in indexes)):
                refused[index] = approval_result(
                    "Tool gate is unavailable; the tool was not executed.", None, "unavailable")
                await self.runs.event(context.run_id, "tool_call_refused", {
                    "tool_call_id": call.id, "name": call.name, "gate": "write",
                    "reason": "unavailable", "error_type": type(error).__name__,
                })
            return refused, grants
        for index, outcome in zip(indexes, outcomes):
            if outcome.approved and outcome.approval_id is not None:
                grants[index] = Grant(outcome.approval_id, outcome.note)
            else:
                decision = gate.refusal(outcome)
                refused[index] = approval_result(decision.reason, decision.approval_id, decision.code,
                                                 attempt=attempts.get(identities[index]))
        return refused, grants


def with_approval(result: AgentToolResult, grant: Grant, tool_name: str) -> AgentToolResult:
    """Put the page's answer into the result the model reads.

    C5 measured the gap this closes: every run in that acceptance had a real
    approval card, a consumed grant and the expected file on disk, and the final
    answer still said no approval had been requested. The model never sees the
    page and the question is answered before the tool runs, so the result is the
    only place the decision can reach it. The wording says both what happened
    and what not to say, because "do not invent tool output" in the system
    prompt did not cover a fact the model had no way to observe.
    """
    line = (f"Approval: the user approved this {tool_name} call in the page before it ran "
            f"(approval {str(grant.approval_id)[:8]}). When you describe what happened, say it was "
            f"approved; do not report that no approval was requested.")
    if grant.note:
        line += f"\nThe user added with the approval: {_note_text(grant.note)}"
    details = dict(result.details) if isinstance(result.details, dict) else {}
    details["approval"] = "approved"
    details["approval_id"] = str(grant.approval_id)
    if grant.note:
        # The full remark stays in the record; only the model-facing copy is
        # bounded, so a long paste cannot crowd out the result it annotates.
        details["approval_note"] = grant.note
    return AgentToolResult(
        content=[TextContent(line), *result.content], details=details,
        structured_content=result.structured_content, usage=result.usage,
        is_error=result.is_error, terminate=result.terminate,
        outcome_unknown=result.outcome_unknown)


#: A note is context, not content: the page caps one at 2000 characters, and a
#: small context window cannot afford to spend that on a remark in front of the
#: tool output it is annotating.
NOTE_CHARS = 500


def _note_text(note: str) -> str:
    return note if len(note) <= NOTE_CHARS else note[:NOTE_CHARS].rstrip() + " …"


def approval_result(message: str, approval_id, reason: str, *, attempt: int | None = None):
    """A refusal that says what happened, what it is called, and whether to retry."""
    return AgentToolResult(
        content=[TextContent(message)], is_error=True,
        details={"approval": reason, "approval_id": str(approval_id) if approval_id else None,
                 "execution_started": False,
                 **annotate_failure(None, reason, attempt)},
    )


def with_failure(result: AgentToolResult, attempt: int | None) -> AgentToolResult:
    """Name what kind of failure this is, and say the unknown-outcome case out loud."""
    if not result.is_error:
        if attempt is None:
            return result
        return AgentToolResult(
            content=result.content,
            details={**(result.details if isinstance(result.details, dict) else {}), "attempt": attempt},
            structured_content=result.structured_content, usage=result.usage,
            is_error=result.is_error, terminate=result.terminate,
            outcome_unknown=result.outcome_unknown)
    code = "outcome_unknown" if result.outcome_unknown else "execution_failed"
    content = ([TextContent(UNKNOWN_OUTCOME_NOTE), *result.content]
               if result.outcome_unknown else result.content)
    # An unknown outcome must be read, not skimmed: the note goes first, and the
    # tool's own text stays behind it.
    return AgentToolResult(
        content=content,
        details=annotate_failure(result.details, code, attempt),
        structured_content=result.structured_content, usage=result.usage,
        is_error=True, terminate=result.terminate, outcome_unknown=result.outcome_unknown)


def refused_outcome(call: ToolCall, result: AgentToolResult) -> ToolOutcome:
    return ToolOutcome(result, ToolResultMessage(
        tool_call_id=call.id, tool_name=call.name, content=result.content, is_error=True,
        timestamp=time_ns() // 1_000_000, details=result.details))
