"""Model/tool loop with commit-driven state, bounded batches and explicit endings."""

import asyncio
import inspect
import logging
import json
import os
from dataclasses import dataclass, field, replace
import math
from collections.abc import Callable
from time import time_ns
from uuid import UUID

from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from chagent.boundaries import validate_workspace
from chagent.agent.budget import RunBudget
from chagent.agent.types import FinishDecision, RunState
from chagent.agent.stream_writer import TextStreamWriter
from chagent.agent.turn_note import turn_note
from chagent.agent.work_plan import WorkPlan, user_waived
from chagent.context.builder import BuiltContext, ContextBudgetError, ContextBuilder
from chagent.context.manager import ContextManager
from chagent.memory.service import MemoryService
from chagent.domain.memories import MemoryProposal
from chagent.domain.messages import AssistantMessage, TextContent, ToolCall, UserMessage
from chagent.domain.recovery import build_recovery_note
from chagent.domain.runs import RunEndReason, RunResult
from chagent.models.base import Model, ModelClient, ModelRequest
from chagent.models.events import ContentDeltaEvent, DoneEvent, ErrorEvent, StartEvent, ToolCallEndEvent
from chagent.storage.repositories import ConversationRepository, RunRepository, RunOwnershipLost
from chagent.tools.executor import ToolExecutor
from chagent.tools.base import AgentToolResult
from chagent.tools.context import ToolContext
from chagent.tools.scheduler import StreamPrefetcher, ToolScheduler
from chagent.tools.workspace import WorkspaceFS
from chagent.workspace_manifest import ManifestCache, snapshot, snapshot_incremental, diff
from chagent.hostexec.network_audit import NetworkAudit

logger = logging.getLogger(__name__)


def _incremental_manifest_enabled() -> bool:
    raw = os.environ.get("CHAGENT_INCREMENTAL_MANIFEST", "true").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _streaming_prefetch_enabled() -> bool:
    raw = os.environ.get("CHAGENT_STREAMING_PREFETCH", "true").strip().lower()
    return raw not in {"0", "false", "off", "no"}


@dataclass(slots=True)
class _ManifestTracker:
    before_task: asyncio.Task | None = None
    before: dict | None = None
    before_recorded: bool = False
    mutated_paths: set[str] = field(default_factory=set)
    any_mutation: bool = False
    needs_full_after: bool = False


def _extract_mutated_paths(call: ToolCall, result: AgentToolResult | None) -> tuple[set[str], bool]:
    """Return (paths, exact) touched by a non-command mutating tool call.

    Returns ``exact=False`` (triggering a full post-run snapshot) whenever a
    mutating call may have produced implicit filesystem side effects (such as
    ``apply_patch`` deletions creating ``.chagent/trash/<uuid>/*`` entries,
    partial multi-file patch failures, or unknown/unverified tool outcomes).
    """
    if result is None or result.outcome_unknown:
        return set(), False
    details = result.details if isinstance(result.details, dict) else {}
    if result.is_error:
        # Refused/invalid calls that never started execution cannot have mutated disk.
        if details.get("execution_started") is False:
            return set(), True
        return set(), False
    if call.name == "create_directory":
        # Directory creation creates no regular files; manifest tracks regular files only.
        return set(), True
    if call.name == "apply_patch":
        files = details.get("files")
        if not isinstance(files, list) or not files:
            return set(), False
        paths: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                return set(), False
            # Deletions move payloads into .chagent/trash/<uuid>/{metadata.json,payload}.
            if item.get("action") == "deleted":
                return set(), False
            val = item.get("path")
            if not isinstance(val, str) or not val.strip():
                return set(), False
            paths.add(val)
        return paths, True
    if call.name in {"write_file", "edit_file", "create_file"}:
        paths = set()
        val = details.get("path")
        if isinstance(val, str) and val.strip():
            paths.add(val)
        args = call.arguments if isinstance(call.arguments, dict) else {}
        arg_path = args.get("path")
        if isinstance(arg_path, str) and arg_path.strip():
            paths.add(arg_path)
        return paths, bool(paths)
    # Any other mutating tool (e.g., collect_file or custom tool): fall back safely.
    return set(), False


class RunFailedError(RuntimeError):
    def __init__(self, run_id: UUID, reason: str, end_reason: RunEndReason = "execution_error"):
        self.run_id = run_id
        self.end_reason = end_reason
        super().__init__(reason)


class RunExecutionError(RuntimeError):
    """A classified runtime failure, separate from tool-level error results."""

    def __init__(self, reason: str, end_reason: RunEndReason):
        self.end_reason = end_reason
        super().__init__(reason)


def decide_next_step(results: list[AgentToolResult]) -> FinishDecision:
    if not results:
        return FinishDecision("complete", "model_stop")
    if all(result.terminate for result in results):
        return FinishDecision("complete", "tool_requested_stop")
    return FinishDecision("continue", "tool_results_ready")


def validated_calls(message: AssistantMessage) -> list[ToolCall]:
    """Validate the entire committed response before any tool can run."""
    if message.stop_reason in {"error", "aborted"}:
        raise RunExecutionError(message.error_message or "Model request failed",
                                "model_aborted" if message.stop_reason == "aborted" else "model_error")
    calls = [block for block in message.content if isinstance(block, ToolCall)]
    if message.stop_reason == "length":
        # Even parseable arguments may be silently incomplete after truncation.
        raise RunExecutionError("Model output was truncated; tools were not executed", "output_limit")
    if not calls:
        if message.stop_reason != "stop":
            raise RunExecutionError("Model requested tools but supplied no calls", "model_protocol_error")
        return []
    if message.stop_reason != "toolUse":
        raise RunExecutionError("Tool calls require toolUse stop reason", "model_protocol_error")
    if len({call.id for call in calls}) != len(calls):
        raise RunExecutionError("Duplicate tool call IDs in one response", "model_protocol_error")
    return calls


class AgentRunner:
    heartbeat_interval = 5.0

    def __init__(
        self, model: Model, client: ModelClient, context: ContextBuilder,
        tools: ToolExecutor, conversations: ConversationRepository, runs: RunRepository,
        max_turns: int = 48, timeout: float = 60, wall_timeout: float | None = None,
        context_manager: ContextManager | None = None,
        memory_service: MemoryService | None = None,
        max_tool_concurrency: int = 4,
        memory_worker=None,
        task_execution=None,
        working_directory: str = ".",
    ):
        if max_turns < 1 or not math.isfinite(timeout) or timeout <= 0 or (wall_timeout is not None and
                (not math.isfinite(wall_timeout) or wall_timeout <= 0)):
            raise ValueError("Run limits must be positive and finite")
        self.working_directory = working_directory
        self.task_execution = task_execution
        self.model = model
        self.client = client
        self.context = context
        self.context_manager = context_manager
        self.memory_service = memory_service
        self.memory_worker = memory_worker
        self.tools = tools
        #: Legacy mode mapping. Unified production runners map both values to
        #: the same executor; diagnostic runners can keep separate faces.
        self.tool_faces: dict[str, ToolExecutor] | None = None
        self.conversations = conversations
        self.runs = runs
        self.scheduler = ToolScheduler(runs, max_concurrency=max_tool_concurrency)
        self.max_turns = max_turns
        self.timeout = timeout
        self.wall_timeout = wall_timeout
        self._tasks: dict[UUID, asyncio.Task] = {}
        self._states: dict[UUID, RunState] = {}
        # Set by bootstrap; absent in tests that drive the loop directly.
        self.sandbox = None
        # Session processes outlive their invocation, never their run.
        self.processes = None
        self._workspace_identities = {}
        #: One digest cache per workspace. A run inventories the tree twice and
        #: consecutive runs see the same files, so re-hashing them every turn is
        #: the fixed cost this removes. Bounded like the identity map: a process
        #: that stops watching a workspace may forget it, at the price of one
        #: full scan when it comes back.
        self._manifest_caches: dict[str, ManifestCache] = {}
        #: Four workspaces, each capped at one scan's worth of entries: the map
        #: is a hot-path optimisation, not a cache worth growing for a directory
        #: this process has stopped serving.
        self._manifest_cache_limit = 4
        self._manifest_after_recorded: set[UUID] = set()
        self._manifest_trackers: dict[UUID, _ManifestTracker] = {}
        self._network_after_recorded: set[UUID] = set()

    def cancel(self, run_id: UUID) -> bool:
        task = self._tasks.get(run_id)
        # A second cancellation must not interrupt persistence of the terminal state.
        return (True if task.cancelling() else task.cancel()) if task is not None else False

    async def run(self, session_id: UUID, text: str = "", *, supersede_from: int | None = None,
                  on_started: Callable[[UUID], None] | None = None) -> RunResult:
        """Drive one run to a terminal state.

        ``supersede_from`` retires a suffix of the transcript in the same
        transaction that opens the run: a regeneration passes it with no text
        (the question is already there), an edit passes it with the new text.
        """
        if not text.strip() and supersede_from is None:
            raise ValueError("Input must not be empty")
        # Also recover on CLI entry and before a new web run is admitted.
        while await self.runs.reap_expired():
            pass
        message = (UserMessage(content=text, timestamp=time_ns() // 1_000_000)
                   if text.strip() else None)
        run_id = await self.runs.begin(session_id, message, supersede_from=supersede_from)
        task = asyncio.current_task()
        if task is not None:
            self._tasks[run_id] = task
        heartbeat_error = None

        async def heartbeat():
            nonlocal heartbeat_error
            try:
                while True:
                    await asyncio.sleep(self.heartbeat_interval)
                    await self.runs.heartbeat(run_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                heartbeat_error = error
                if task is not None:
                    task.cancel()

        heartbeat_task = asyncio.create_task(heartbeat(), name=f"run-heartbeat-{run_id}")
        # A pausable budget rather than asyncio.timeout: waiting for a human is
        # not the run spending its execution time (see agent/budget.py).
        budget = RunBudget(self.timeout, lambda: task.cancel() if task is not None else None,
                           wall_seconds=self.wall_timeout)
        manifest_root = None
        manifest_before = None
        network_audit = None
        try:
            budget.start()
            if on_started is not None:
                on_started(run_id)
            state = await self._load_state(run_id, session_id)
            self._states[run_id] = state
            manifest_root = state.session.workspace
            if self.task_execution is None and _incremental_manifest_enabled():
                tracker = _ManifestTracker(
                    before_task=asyncio.create_task(
                        asyncio.to_thread(snapshot, manifest_root, self._manifest_cache(manifest_root)),
                        name=f"manifest-before-{run_id}",
                    )
                )
                self._manifest_trackers[run_id] = tracker
                manifest_before = None
            else:
                manifest_before = await self._record_manifest_before(run_id, manifest_root)
            if self.sandbox is not None and self.sandbox.settings.host_controller:
                network_audit = NetworkAudit(self.sandbox, manifest_root, run_id)
                available = await network_audit.start()
                await self.runs.event(run_id, "network_monitor_started", {"available": available})
                if not available:
                    raise RunExecutionError("Workspace network monitor is unavailable", "execution_error")
            command = (self.memory_service.explicit_command(state)
                       if self.memory_service is not None else None)
            result = (await self._explicit_memory(state, command) if command is not None
                      else await self._loop(state, budget))
            async def commit(connection):
                # Explicit memories are deterministic; automatic extraction only
                # enqueues a job so this answer never waits for a second model call.
                await self.memory_service.on_completed(
                    connection, session_id, run_id, state=state, has_answer=result.message is not None,
                    end_reason=result.end_reason)
            if self.sandbox is not None and hasattr(self.sandbox, "stop_run_bg"):
                # Stop container background processes BEFORE final network & manifest audit
                # so late background side effects cannot escape auditing.
                stopped_bg, bg_ok = await self.sandbox.stop_run_bg(run_id)
                if not bg_ok:
                    await self.runs.event(run_id, "container_bg_cleanup_failed", {
                        "stopped": stopped_bg, "cleanup_confirmed": False,
                    })
                    if network_audit is not None and run_id not in self._network_after_recorded:
                        await network_audit.stop()
                        await self.runs.event(run_id, "network_audit_incomplete", {
                            "reason": "bg_cleanup_unconfirmed",
                        })
                        self._network_after_recorded.add(run_id)
                    if run_id not in self._manifest_after_recorded:
                        await self.runs.event(run_id, "workspace_manifest_unavailable", {
                            "phase": "after", "reason": "bg_cleanup_unconfirmed",
                        })
                        self._manifest_after_recorded.add(run_id)
                    raise RunExecutionError(
                        "Container background process cleanup could not be confirmed",
                        "execution_error",
                    )
            await self._record_network_after(run_id, network_audit)
            await self._record_manifest_after(run_id, manifest_root, manifest_before)
            await self.runs.finish(run_id, "completed", end_reason=result.end_reason,
                                   on_completed=commit if self.memory_service is not None else None)
            # The answer is committed, so the only thing left worth doing with this
            # run is making the next one cheap. It runs behind the response, on the
            # token this process still holds for the now-terminal run.
            if (self.context_manager is not None and result.message is not None
                    and result.end_reason == "model_stop"):
                token = self.runs.database.run_owners.get(run_id)
                if token is not None:
                    self.context_manager.schedule_post_turn(
                        session_id=session_id, run_id=run_id, state=state, model=self.model,
                        client=self.client, post_run_token=token,
                        prompt_mode=self.prompt_mode_for(state.session.mode),
                        deferred=self.executor_for(state.session.mode).registry.deferred_index(),
                    )
            if self.memory_worker is not None and result.message is not None:
                self.memory_worker.wake()
        except asyncio.CancelledError:
            if heartbeat_error is not None:
                raise RunFailedError(run_id, "Run heartbeat failed; ownership is uncertain", "storage_error") from heartbeat_error
            if budget.expired:
                await self._close_if_running(run_id, "failed", "Run exceeded its time budget", "run_timeout",
                                             manifest_root, manifest_before, network_audit)
                raise RunFailedError(run_id, "Run exceeded its time budget", "run_timeout") from None
            await self._close_if_running(run_id, "cancelled", "Run cancelled", "user_cancelled",
                                         manifest_root, manifest_before, network_audit)
            raise
        except RunOwnershipLost as error:
            raise RunFailedError(run_id, str(error), "storage_error") from error
        except Exception as error:
            reason = f"{type(error).__name__}: {error}"
            if isinstance(error, RunExecutionError):
                end_reason = error.end_reason
            elif isinstance(error, ContextBudgetError):
                end_reason = "context_budget_exhausted"
            elif isinstance(error, TimeoutError):
                end_reason = "run_timeout"
            elif isinstance(error, (DatabaseError, PoolTimeout)):
                end_reason = "storage_error"
            else:
                end_reason = "execution_error"
            status = "cancelled" if end_reason == "model_aborted" else "failed"
            await self._close_if_running(run_id, status, reason, end_reason,
                                         manifest_root, manifest_before, network_audit)
            raise RunFailedError(run_id, reason, end_reason) from error
        else:
            return result
        finally:
            budget.stop()
            if network_audit is not None and network_audit.finished is None:
                await network_audit.stop()
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            processes_reaped = self.processes is None
            if self.processes is not None:
                try:
                    # A session process deliberately outlives its tool call, so
                    # nothing else would reap it: the run's end is the only
                    # promise the child gets. A cancelled run must still do this
                    # before its terminal state is written.
                    await self.processes.terminate_run(run_id)
                    processes_reaped = True
                except BaseException as error:
                    # Keeping the run's outcome and terminal state matters more
                    # than the failure here, but a leaked process group is worth
                    # a line: nothing else will reap it.
                    logger.warning("Could not terminate run processes (%s)", type(error).__name__)
            if self.task_execution is not None and self.task_execution.run_id == run_id:
                cleanup_event, cleanup_error = "task_run_released", None
                try:
                    await self.task_execution.release(run_id)
                except (OSError, RuntimeError) as error:
                    cleanup_event, cleanup_error = "task_cleanup_unknown", str(error)[:500]
                try:
                    await self.runs.audit_event(run_id, cleanup_event, {
                        **self.task_execution.evidence(), "reason": cleanup_error})
                except Exception:
                    # The task's recovery file remains authoritative if storage is down.
                    logger.exception("Could not persist task release audit")
            if self.sandbox is not None and processes_reaped:
                try:
                    cleanup = self.sandbox.release(run_id)
                    if inspect.isawaitable(cleanup):
                        await cleanup
                except (OSError, RuntimeError):
                    logger.exception("Could not remove run scratch")
            try:
                # Stops the flush task and commits or drops the tail. A cancelled
                # run may raise here; it must never mask the run's own outcome.
                await self.runs.close_events(run_id)
            except BaseException as error:
                logger.warning("Could not close the event batch (%s)", type(error).__name__)
            self.runs.database.run_owners.pop(run_id, None)
            self._tasks.pop(run_id, None)
            self._states.pop(run_id, None)
            self._manifest_after_recorded.discard(run_id)
            tracker = self._manifest_trackers.pop(run_id, None)
            if tracker is not None and tracker.before_task is not None:
                if not tracker.before_task.done():
                    tracker.before_task.cancel()
                await asyncio.gather(tracker.before_task, return_exceptions=True)
            self._network_after_recorded.discard(run_id)
            if self.context_manager is not None:
                await self.context_manager.release(run_id)
            try:
                # A pending question must not outlive its run.
                await self.scheduler.cancel_approvals(run_id)
            except BaseException as error:
                logger.warning("Could not cancel pending approvals (%s)", type(error).__name__)
            try:
                async with self.runs.database.connection() as connection:
                    await connection.execute("UPDATE file_outputs SET status='cancelled',payload=NULL WHERE run_id=%s AND status='pending' AND EXISTS (SELECT 1 FROM runs WHERE id=%s AND status='cancelled')", (run_id,run_id))
            except Exception as error:
                # Pending outputs then stay pending until expiry; say so rather
                # than leaving a row the user cannot explain.
                logger.warning("Could not cancel pending file outputs (%s)", type(error).__name__)
            self.scheduler.release(run_id)
            if self.memory_service is not None:
                self.memory_service.release(run_id)

    def _append_turn_note(self, built: BuiltContext, iteration: int, next_step: str = "") -> None:
        """Keep progress advice out of the transcript and drop it on overflow."""
        note = UserMessage(turn_note(iteration, self.max_turns, next_step=next_step), time_ns() // 1_000_000)
        messages = built.request.messages
        counter = getattr(self.context, "counter", None)
        budget_of = getattr(self.context, "input_budget", None)
        if counter is not None and budget_of is not None:
            if (getattr(built, "priced_by", None) is counter
                    and len(messages) == built.snapshot.message_count):
                # The original check counted wire messages, even when observed
                # provider usage superseded the coarse estimate for selection.
                cost = (built.snapshot.coarse_token_estimate + built.snapshot.memory_token_estimate
                        + counter.count([note]))
            else:
                cost = counter.count([*messages, note])
            if cost > budget_of(self.model):
                # Preserve the original scheduling note in tight contexts.
                if next_step:
                    self._append_turn_note(built, iteration)
                return
        messages.append(note)

    def _manifest_cache(self, root) -> ManifestCache:
        """The digest cache for one workspace, oldest evicted first."""
        key = str(root)
        cache = self._manifest_caches.pop(key, None)
        if cache is None:
            if len(self._manifest_caches) >= self._manifest_cache_limit:
                self._manifest_caches.pop(next(iter(self._manifest_caches)))
            cache = ManifestCache()
        # Re-inserting keeps the eviction order least-recently-used.
        self._manifest_caches[key] = cache
        return cache

    async def _ensure_manifest_before(self, run_id: UUID, root) -> dict | None:
        """Await the background ``before`` scan and persist its event once."""
        tracker = self._manifest_trackers.get(run_id)
        if tracker is None:
            return None
        if tracker.before_recorded:
            return tracker.before
        task = tracker.before_task
        tracker.before_task = None
        try:
            before = (await task) if task is not None else await asyncio.to_thread(
                snapshot, root, self._manifest_cache(root))
            if before is None:
                await self.runs.event(run_id, "workspace_manifest_unavailable", {"phase": "before"})
                tracker.before = None
            else:
                await self.runs.event(run_id, "workspace_manifest_before", before)
                tracker.before = before
        except RunOwnershipLost:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Could not inventory workspace before run (%s)", type(error).__name__)
            await self.runs.event(run_id, "workspace_manifest_error",
                                  {"phase": "before", "reason": type(error).__name__})
            tracker.before = None
        finally:
            tracker.before_recorded = True
        return tracker.before

    async def _record_manifest_before(self, run_id: UUID, root) -> dict | None:
        try:
            before = (await self.task_execution.snapshot(run_id) if self.task_execution is not None
                      else await asyncio.to_thread(snapshot, root, self._manifest_cache(root)))
            if before is None:
                await self.runs.event(run_id, "workspace_manifest_unavailable", {"phase": "before"})
                return None
            await self.runs.event(run_id, "workspace_manifest_before", before)
            return before
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Could not inventory workspace before run (%s)", type(error).__name__)
            await self.runs.event(run_id, "workspace_manifest_error",
                                  {"phase": "before", "reason": type(error).__name__})
            return None

    async def _record_manifest_after(self, run_id: UUID, root, before: dict | None) -> None:
        if run_id in self._manifest_after_recorded or root is None:
            return
        tracker = self._manifest_trackers.get(run_id)
        if tracker is not None:
            before = await self._ensure_manifest_before(run_id, root)
        try:
            if self.task_execution is not None:
                after = await self.task_execution.snapshot(run_id)
            elif tracker is not None and before is not None and not tracker.any_mutation:
                # Read-only / Q&A run: skip redundant full-tree scan.
                after = before
            elif (tracker is not None and before is not None
                  and not tracker.needs_full_after and before.get("complete")):
                after = await asyncio.to_thread(
                    snapshot_incremental, root, before, tracker.mutated_paths, self._manifest_cache(root))
            else:
                after = await asyncio.to_thread(snapshot, root, self._manifest_cache(root))
            if after is None:
                await self.runs.event(run_id, "workspace_manifest_unavailable", {"phase": "after"})
                self._manifest_after_recorded.add(run_id)
                return
            summary = diff(before, after) if before is not None else None
            await self.runs.event(run_id, "workspace_manifest_after", {**after, "diff": summary})
            self._manifest_after_recorded.add(run_id)
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Could not inventory workspace after run (%s)", type(error).__name__)
            await self.runs.event(run_id, "workspace_manifest_error",
                                  {"phase": "after", "reason": type(error).__name__})

    async def _record_network_after(self, run_id: UUID, audit: NetworkAudit | None) -> None:
        if audit is None or run_id in self._network_after_recorded:
            return
        data = await audit.stop()
        await self.runs.event(run_id, "network_observed", data)
        self._network_after_recorded.add(run_id)

    async def _close_if_running(self, run_id: UUID, status: str, reason: str, end_reason: RunEndReason,
                                manifest_root=None, manifest_before: dict | None = None,
                                network_audit: NetworkAudit | None = None) -> None:
        """Close a run from an exception handler without leaking storage errors.

        ``finish`` re-checks ownership, and an exception raised inside an
        ``except`` block is not caught by a sibling ``except RunOwnershipLost``:
        it would escape ``run`` as an unclassified exception. Ownership loss is
        reported as a classified failure instead, and the row is left to the
        reaper rather than falsely marked cancelled.
        """
        row = await self.runs.get(run_id)
        if row is None or row["status"] != "running":
            return
        try:
            bg_ok = True
            if self.sandbox is not None and hasattr(self.sandbox, "stop_run_bg"):
                try:
                    stopped_bg, bg_ok = await self.sandbox.stop_run_bg(run_id)
                    if not bg_ok:
                        await self.runs.event(run_id, "container_bg_cleanup_failed", {
                            "stopped": stopped_bg, "cleanup_confirmed": False,
                        })
                except Exception:
                    bg_ok = False
                    logger.warning("Could not stop container background processes before closing run")
            try:
                if not bg_ok:
                    if network_audit is not None and run_id not in self._network_after_recorded:
                        await network_audit.stop()
                        await self.runs.event(run_id, "network_audit_incomplete", {
                            "reason": "bg_cleanup_unconfirmed",
                        })
                        self._network_after_recorded.add(run_id)
                    if run_id not in self._manifest_after_recorded:
                        await self.runs.event(run_id, "workspace_manifest_unavailable", {
                            "phase": "after", "reason": "bg_cleanup_unconfirmed",
                        })
                        self._manifest_after_recorded.add(run_id)
                else:
                    await self._record_network_after(run_id, network_audit)
                    await self._record_manifest_after(run_id, manifest_root, manifest_before)
            except (DatabaseError, PoolTimeout):
                # An already failed event buffer can still be dropped by finish.
                # Preserve the original storage failure and terminal run event.
                logger.warning("Could not persist final workspace inventory after storage failure")
            await self.runs.finish(run_id, status, reason, end_reason=end_reason)
        except RunOwnershipLost as error:
            raise RunFailedError(run_id, str(error), "storage_error") from error

    def executor_for(self, mode: str | None) -> ToolExecutor:
        """The tool face one run may use, chosen once and never switched.

        Disabled modes are refused here as well as by the HTTP layer, so
        restoring an old session through Python cannot silently change its tools.
        """
        faces = self.tool_faces
        if faces is None:
            return self.tools
        if (mode or "work") not in faces:
            raise ValueError("Session mode is disabled")
        return faces[mode or "work"]

    def prompt_mode_for(self, mode: str | None) -> str | None:
        if getattr(self, "unified", False):
            return "unified"
        return mode if self.tool_faces is not None else None

    async def _load_state(self, run_id: UUID, session_id: UUID) -> RunState:
        session = await self.conversations.get_session(session_id)
        root = validate_workspace(session.workspace)
        info = root.stat()
        identity = (info.st_dev, info.st_ino)
        if len(self._workspace_identities) > 4096:
            # Bound the map in a long-lived process. A session evicted here gets
            # a fresh baseline on its next run: the comparison it would have made
            # is against a directory this process stopped watching, not a lost
            # guarantee.
            for stale in list(self._workspace_identities)[:1024]:
                self._workspace_identities.pop(stale, None)
        previous = self._workspace_identities.setdefault(session_id, identity)
        if previous != identity:
            raise PermissionError("Session workspace directory was replaced")
        if self.task_execution is not None:
            await self.task_execution.bind(session_id, run_id, root)
            await self.runs.event(run_id, "task_environment_bound", self.task_execution.evidence())
        history = await self.conversations.messages(session_id, current_run=run_id, project_artifacts=True)
        # Never replay an imported workflow from a previous run as fresh authority.
        # The original audited message stays in storage; reloading requires an enabled skill.
        from dataclasses import replace
        from chagent.domain.messages import ToolResultMessage
        history = [replace(item, message=replace(item.message,
                    content=[TextContent('Previous user skill result omitted. Search and read the enabled skill again.')],
                    details=None, artifact=None))
                   if isinstance(item.message, ToolResultMessage)
                   and item.message.tool_name in {'read_user_skill', 'search_user_skills'}
                   else item for item in history]
        task_state = await self.conversations.task_state(session_id)
        summary = await self.context_manager.summaries.latest(session_id, current_run=run_id) if self.context_manager else None
        note = build_recovery_note(await self.runs.recovery_facts(session_id, current_run=run_id))
        if note is not None:
            # Audit only: the note itself is rebuilt from structured records and
            # never persisted as a message, so it cannot be replayed or paired
            # with a tool call.
            await self.runs.event(run_id, "recovery_projected", {
                "fact_count": note.fact_count, "source_runs": list(note.run_ids),
            })
        state = RunState(run_id, session, history, task_state, summary, recovery=note, workspace_identity=identity)
        if self.executor_for(session.mode).registry.get('read_user_skill') is not None:
            from chagent.user_skills import UserSkillStore
            state.user_skills = {str(row['id']): row for row in
                                await UserSkillStore(self.runs.database).list(enabled=True)}
        if self.task_execution is not None:
            state.environment = self.task_execution.environment
        if self.sandbox is not None:
            settings = self.sandbox.settings
            if settings.containerized:
                if settings.host_controller:
                    state.environment = (
                        "Boundary: container per workspace. Ordinary commands, tests and builds run in the "
                        "workspace's Docker container. host_exec runs a command on the user's computer and "
                        "needs one page approval per request; a native process started with yield_time_ms is "
                        "managed with host_process, where every stdin write needs its own approval. "
                        "Maven, Java and Node are installed. Do not use nohup."
                    )
                else:
                    state.environment = (
                        "Boundary: container. Commands run inside the container, can access the network, "
                        "and see only mounted workspaces. Maven, Java and Node are installed. "
                        "Use process(action='read' or 'stop') for long-running commands; do not use nohup."
                    )
        if self.memory_service is not None and self.memory_service.explicit_command(state) is not None:
            # The command is answered without a model, so nothing reads the
            # workspace: skipping the scan keeps it out of large trees' way.
            return state
        if self.task_execution is None:
            from chagent.context.repo_map import load_agents_md
            agents = await asyncio.to_thread(load_agents_md, root, expected_identity=identity,
                                             subdirectory=self.working_directory)
            if agents:
                state.environment = "\n\n".join(filter(None, [state.environment, agents]))
        if self.sandbox is not None:
            # Run-static, like the environment snapshot: the probe is cached per
            # policy, so this costs one subprocess sweep per process, not per run.
            await self.runs.event(run_id, "boundary_applied", await self.sandbox.audit(session.workspace, owner=run_id))
        return state

    async def _explicit_memory(self, state: RunState, proposal: MemoryProposal) -> RunResult:
        """Answer a deterministic memory command without a provider call.

        The row itself is written by ``on_completed`` inside the completion
        transaction, so a model turn could only restate it. Skipping the model
        is not an optimisation: handed the command plus a workspace snapshot, a
        model reliably writes its own ``MEMORY.md`` as well, and that file
        returns on the next run through ``AGENTS.md`` as a second, unreviewed
        copy of the same fact.
        """
        run_id, session_id = state.run_id, state.session.id
        answer = f"已记录到长期记忆（{proposal.scope}）：{proposal.key}"
        message = AssistantMessage([TextContent(answer)], self.model.api, self.model.provider,
                                   self.model.id, time_ns() // 1_000_000, "stop")
        await self.runs.emit(run_id, "text_delta", {"delta": answer, "count": 1})
        await self.runs.event(run_id, "memory_command_resolved",
                              {"scope": proposal.scope, "key": proposal.key})
        state.append_committed(await self.runs.save_notice(run_id, session_id, message))
        await self.runs.flush_events(run_id)
        return RunResult(run_id, session_id, message, "explicit_memory")

    async def _prepare_turn(self, state: RunState, executor: ToolExecutor,
                            prompt_mode: str | None, next_step: str = "") -> BuiltContext:
        """Refresh declarations before context selection, then add transient inputs."""
        session_id, run_id = state.session.id, state.run_id
        state.refresh_tools(executor.registry)
        try:
            if self.context_manager is not None:
                built = await self.context_manager.prepare(
                    session_id, run_id, self.model, self.client, state.tools, state=state,
                    prompt_mode=prompt_mode, deferred=executor.registry.deferred_index())
            else:
                built = await self.context.build(state.history, self.model, state.tools,
                                                 task_state=state.task_state, current_run_id=run_id,
                                                 recovery=state.recovery, environment=state.environment,
                                                 deferred=executor.registry.deferred_index())
        except ContextBudgetError as error:
            await self.runs.event(run_id, "context_rejected", {
                "reason": str(error), "required_tokens": error.required_tokens,
                "input_budget": error.input_budget,
            })
            raise
        if self.memory_service is not None:
            built = await self.memory_service.enrich(built, session_id, run_id, state=state)
        if state.iteration:
            self._append_turn_note(built, state.iteration, next_step)
        return built

    async def _model_turn(
        self,
        state: RunState,
        built: BuiltContext,
        *,
        on_tool_call_end: Callable[[ToolCall], None] | None = None,
    ) -> tuple[UUID, AssistantMessage]:
        """Leave the active call visible to failure handling until its response commits."""
        session_id, run_id = state.session.id, state.run_id
        model_call_id = await self.runs.start_model_call(run_id, state.iteration, built)
        # Local outbound metadata is deliberately absent from the stored
        # model-call request, which remains an audit of the raw transcript.
        built.request.workspace = state.session.workspace
        built.request.run_id = run_id
        built.request.session_id = session_id
        state.active_model_call_id = model_call_id
        message = await self._response(run_id, built.request, on_tool_call_end=on_tool_call_end)
        record = await self.runs.save_response(run_id, session_id, model_call_id, message)
        state.append_committed(record)
        state.record_usage(message.usage, after_sequence=record.sequence,
                           memory_tokens=built.snapshot.memory_token_estimate,
                           coarse_tokens=built.snapshot.coarse_token_estimate)
        state.active_model_call_id = None
        return model_call_id, message

    async def _loop(self, state: RunState, budget=None) -> RunResult:
        # Legacy session mode still selects its stored face in diagnostic builds.
        # Production unified runners map both legacy values to one executor.
        executor = self.executor_for(state.session.mode)
        prompt_mode = self.prompt_mode_for(state.session.mode)
        # Frozen task profiles and legacy sessions keep their original prompts.
        plan = WorkPlan() if prompt_mode == "unified" else None
        if plan is None:
            return await self._run_turns(state, budget, executor, prompt_mode, None, "")
        content = state.current_input.message.content
        request = content if isinstance(content, str) else "\n".join(
            block.text for block in content if isinstance(block, TextContent))
        plan.user_waived_verification = user_waived(request)
        try:
            result = await self._run_turns(state, budget, executor, prompt_mode, plan, request)
        except (RunExecutionError, ContextBudgetError, TimeoutError, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError) and not (budget and budget.expired):
                raise
            reason = getattr(exc, "end_reason", "context_budget_exhausted"
                             if isinstance(exc, ContextBudgetError) else "run_timeout")
            await self._verification_notice(state, plan.outcome(executor.registry, reason))
            raise
        data = plan.outcome(executor.registry)
        warning = await self._verification_notice(state, data)
        if warning and result.message:
            result = replace(result, message=replace(result.message,
                             content=[*result.message.content, TextContent(warning)]))
        return replace(result, verification_outcome=data["verification_outcome"])

    async def _verification_notice(self, state, data):
        await self.runs.event(state.run_id, "verification_outcome", data)
        if data["verification_outcome"] == "completed_verified":
            return ""
        label = "用户豁免验证" if data["user_waived_verification"] else "未通过完整验证"
        warning = f"\n\n⚠ {label}\n" + json.dumps(data, ensure_ascii=False)
        notice = AssistantMessage([TextContent(warning)], self.model.api, self.model.provider,
                                  self.model.id, time_ns() // 1_000_000, "stop")
        await self.runs.emit(state.run_id, "text_delta", {"delta": warning, "count": 1})
        state.append_committed(await self.runs.save_notice(state.run_id, state.session.id, notice))
        return warning

    async def _run_turns(self, state, budget, executor, prompt_mode, plan, request):
        run_id, session_id = state.run_id, state.session.id
        tool_context = ToolContext(
            workspace=state.session.workspace, session_id=session_id, run_id=run_id,
            workspace_id=state.session.workspace_id,
            workspace_identity=state.workspace_identity, deferred=state.deferred,
            file_versions=state.file_versions,
            user_skills=state.user_skills, loaded_user_skills=state.loaded_user_skills,
            task_id=self.task_execution.task_id if self.task_execution is not None else None,
        )
        for iteration in range(self.max_turns):
            WorkspaceFS(state.session.workspace, expected_identity=state.workspace_identity)
            state.iteration = iteration
            built = await self._prepare_turn(state, executor, prompt_mode, plan.next_step if plan else "")
            prefetcher = (
                StreamPrefetcher(
                    self.scheduler,
                    context=tool_context,
                    executor=executor,
                    translate_workspace=self.task_execution is None,
                )
                if _streaming_prefetch_enabled()
                else None
            )
            try:
                model_call_id, message = await self._model_turn(
                    state, built,
                    on_tool_call_end=prefetcher.maybe_start if prefetcher is not None else None,
                )
                calls = validated_calls(message)
                if not calls:
                    await prefetcher.cancel() if prefetcher is not None else None
                    prefetcher = None
                else:
                    # Disposable task commands already address the remote /workspace.
                    # Only local tools need virtual paths restored to their host root.
                    if self.task_execution is None:
                        from chagent.models.outbound import invocation_to_host
                        for call in calls:
                            call.arguments = invocation_to_host(call.arguments, state.session.workspace)
                    tracker = self._manifest_trackers.get(run_id)
                    batch_may_mutate = False
                    if tracker is not None:
                        for call in calls:
                            tool = executor.registry.get(call.name)
                            if tool is None or tool.requires_host_execution:
                                batch_may_mutate = True
                                tracker.any_mutation = True
                                tracker.needs_full_after = True
                            elif tool.mutates_workspace:
                                batch_may_mutate = True
                                tracker.any_mutation = True
                        if batch_may_mutate:
                            # Ensure the baseline snapshot finishes before any tool writes.
                            await self._ensure_manifest_before(run_id, state.session.workspace)
                    try:
                        batch = await self.scheduler.execute_batch(
                            calls, context=tool_context, model_call_id=model_call_id,
                            executor=executor, on_committed=state.append_committed,
                            budget=budget, prefetched=prefetcher,
                        )
                    except BaseException:
                        if tracker is not None and batch_may_mutate:
                            tracker.needs_full_after = True
                        raise
            finally:
                if prefetcher is not None:
                    await prefetcher.cancel()
            if not calls:
                if plan is not None:
                    remaining = self.max_turns - 1 - iteration
                    if (plan.source_modified and not plan.failures and not plan.no_suite
                            and not plan.user_waived_verification and not plan.unavailable):
                        from chagent.tools.tests_runner import detect_suite
                        plan.no_suite = not await asyncio.to_thread(detect_suite, state.session.workspace, fallback="")
                    if remaining < 2 and plan.gate_blocks < plan.max_gate_blocks and plan.source_modified:
                        plan.unavailable = plan.unavailable or "turn_budget"
                    gate_prompt = plan.completion_gate_message(
                        executor.registry, remaining_turns=remaining,
                    )
                    if gate_prompt is not None:
                        await self.runs.event(run_id, "completion_gate_blocked", {
                            "block": plan.gate_blocks,
                            "dirty_files": sorted(plan.dirty_files)[:10],
                            "failed_scopes": [list(scope) for scope in plan.failures],
                        })
                        plan.next_step = gate_prompt
                        continue
                    from chagent.agent.diff_critic import (
                        collect_diff_excerpt, run_diff_critic, should_run_critic,
                    )
                    verified = plan.outcome(executor.registry)["verification_outcome"] == "completed_verified"
                    if verified and should_run_critic(
                        len(plan.changed_files), plan.changed_lines,
                        critic_runs=plan.critic_runs, remaining_turns=remaining,
                    ):
                        plan.critic_runs += 1
                        diff_text = await asyncio.to_thread(
                            collect_diff_excerpt, state.session.workspace, sorted(plan.changed_files),
                            expected_identity=state.workspace_identity,
                        )
                        verdict = await run_diff_critic(
                            self.client, self.model, user_request=request,
                            diff_text=diff_text, test_summary=plan.last_test_summary,
                            workspace=state.session.workspace, run_id=run_id,
                            recorder=self.runs, iteration=self.max_turns,
                        )
                        await self.runs.event(run_id, "diff_critic_completed", {
                            "passed": verdict.passed, "issue_count": len(verdict.issues),
                        })
                        if not verdict.passed:
                            plan.next_step = verdict.revision_prompt()
                            continue
                decision = decide_next_step([])
                return RunResult(run_id, session_id, message, decision.reason)
            if tracker is not None and batch_may_mutate and not tracker.needs_full_after:
                for call, res in zip(calls, batch.results):
                    tool = executor.registry.get(call.name)
                    if tool is not None and tool.mutates_workspace and not tool.requires_host_execution:
                        paths, exact = _extract_mutated_paths(call, res)
                        if exact:
                            tracker.mutated_paths.update(paths)
                        else:
                            tracker.needs_full_after = True
            if batch.stalled:
                # The model was already told the call is unchanged; repeating it
                # again converts a stalled attempt into an explicit ending.
                raise RunExecutionError("Repeated tool calls made no progress", "repeated_tool_call")
            if plan is not None:
                plan.observe(calls, batch.results, executor.registry)
            decision = decide_next_step(batch.results)
            if decision.action == "complete":
                return RunResult(run_id, session_id, None, decision.reason, batch.messages)
        raise RunExecutionError("Maximum model turns exceeded", "turn_limit")

    async def _response(
        self,
        run_id: UUID,
        request: ModelRequest,
        *,
        on_tool_call_end: Callable[[ToolCall], None] | None = None,
    ) -> AssistantMessage:
        async def save(delta: str, count: int):
            # Buffered: the provider stream is never gated by a commit. Order is
            # kept because every other write to this run flushes the buffer
            # first, and this response flushes before it returns.
            await self.runs.emit(run_id, "text_delta", {"delta": delta, "count": count})

        writer = TextStreamWriter(save)

        async def consume():
            started = False
            final: AssistantMessage | None = None
            stream = self.client.stream(request)
            try:
                async for event in stream:
                    if final is not None:
                        raise RunExecutionError("Model emitted an event after its terminal event", "model_protocol_error")
                    if not isinstance(event, ContentDeltaEvent) or event.type != "text_delta":
                        await writer.flush()
                    if isinstance(event, StartEvent):
                        if started:
                            raise RunExecutionError("Model emitted duplicate start events", "model_protocol_error")
                        started = True
                    elif isinstance(event, ErrorEvent):
                        if event.error.stop_reason != event.reason:
                            raise RunExecutionError("Inconsistent model error reason", "model_protocol_error")
                        final = event.error
                    elif not started:
                        raise RunExecutionError("Model emitted an update before start", "model_protocol_error")
                    elif isinstance(event, DoneEvent):
                        if event.message.stop_reason != event.reason:
                            raise RunExecutionError("Inconsistent model completion reason", "model_protocol_error")
                        final = event.message
                    elif isinstance(event, ContentDeltaEvent) and event.type == "text_delta":
                        await writer.append(event.delta)
                    elif isinstance(event, ToolCallEndEvent):
                        if on_tool_call_end is not None:
                            on_tool_call_end(event.tool_call)
                if final is None:
                    raise RunExecutionError("Model stream ended without a terminal event", "model_protocol_error")
                await writer.close()
                return final
            finally:
                if close := getattr(stream, "aclose", None):
                    await close()

        consumer = asyncio.create_task(consume(), name=f"model-stream-{run_id}")
        failure = self.runs.event_failure(run_id)
        waiters = {consumer, writer.task, failure}
        try:
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if writer.task in done:
                # A failed write interrupts a blocked provider, even when the
                # producer has not filled the buffer or received another delta.
                await writer.task
            if failure in done:
                # A rejected event batch must stop the run: output produced from
                # here on could never be recorded.
                await failure
            message = await consumer
            # One barrier per response: every delta of this answer is committed
            # before model_completed, so replay never shows text after the end.
            await self.runs.flush_events(run_id)
            return message
        except BaseException:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            try:
                # Best effort only: preserve the original cancel/model/storage
                # error, and never let an unavailable DB retain this writer.
                async with asyncio.timeout(2):
                    await writer.close()
            except BaseException:
                await writer.stop()
            raise
        finally:
            failure.cancel()
            await asyncio.gather(failure, return_exceptions=True)
