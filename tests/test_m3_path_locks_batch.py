"""M3-2 tests: path-level concurrent write locks and batch DB tool result commits."""

import asyncio
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from chagent.domain.messages import TextContent, ToolCall, ToolResultMessage
from chagent.domain.runs import StoredMessage
from chagent.files import FileService
from chagent.tools.approvals import ApprovalOutcome
from chagent.tools.base import AgentTool, AgentToolResult
from chagent.tools.context import ToolContext
from chagent.tools.executor import ToolExecutor
from chagent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from chagent.tools.gate import WriteGate
from chagent.tools.patch import ApplyPatchTool
from chagent.tools.policy import ApprovalPolicy
from chagent.tools.registry import ToolRegistry
from chagent.tools.scheduler import ToolScheduler
from chagent.tools.workspace import WorkspaceFS


class _BatchTrackingRuns:
    def __init__(self):
        self.single_commits: list[str] = []
        self.batch_commits: list[list[str]] = []
        self.all_committed: list[str] = []
        self.started: list[str] = []
        self._seq = 0

    async def queue_tool_calls(self, run_id: UUID, model_call_id: UUID, calls: list[ToolCall]) -> list[UUID]:
        return [uuid4() for _ in calls]

    async def call_attempts(self, identities: list[UUID]) -> dict[UUID, int]:
        return {tid: 1 for tid in identities}

    async def start_tool_call(self, run_id: UUID, model_call_id: UUID, call: ToolCall, *, record_id: UUID) -> UUID:
        self.started.append(call.id)
        return record_id

    async def save_tool_result(self, run_id: UUID, session_id: UUID, record_id: UUID,
                               result: AgentToolResult, message: ToolResultMessage) -> StoredMessage:
        self.single_commits.append(message.tool_call_id)
        self.all_committed.append(message.tool_call_id)
        self._seq += 1
        return StoredMessage(uuid4(), self._seq, message, run_id)

    async def save_tool_results_batch(
        self, run_id: UUID, session_id: UUID,
        items: list[tuple[UUID, AgentToolResult, ToolResultMessage]],
    ) -> list[StoredMessage]:
        ids = [msg.tool_call_id for _, _, msg in items]
        self.batch_commits.append(ids)
        records = []
        for _, _, msg in items:
            self.all_committed.append(msg.tool_call_id)
            self._seq += 1
            records.append(StoredMessage(uuid4(), self._seq, msg, run_id))
        return records

    async def event(self, run_id: UUID, kind: str, payload: dict) -> None:
        return None


class _ControlledWriteTool(AgentTool):
    def __init__(self, state: dict, name: str = "cwrite"):
        super().__init__(
            name=name, label=name, description="Controlled mutating file tool",
            execution_mode="sequential", mutates_workspace=True, requires_workspace=True,
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "tag": {"type": "string"},
                    "fail": {"type": "boolean"},
                },
                "required": ["path", "tag"],
            },
        )
        self.state = state

    async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
        tag = params["tag"]
        path = params["path"]
        self.state["active"] += 1
        self.state["peak"] = max(self.state["peak"], self.state["active"])
        self.state["trace"].append(("start", tag, path))
        if tag in self.state["started"]:
            self.state["started"][tag].set()
        try:
            if tag in self.state["gates"]:
                await self.state["gates"][tag].wait()
            if params.get("fail"):
                return AgentToolResult([TextContent(f"failed:{tag}")], is_error=True)
            target = context.workspace / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(tag)
            return AgentToolResult([TextContent(f"ok:{tag}")], details={"path": path})
        finally:
            self.state["active"] -= 1
            self.state["trace"].append(("end", tag, path))
            if tag in self.state["ended"]:
                self.state["ended"][tag].set()


class _HostBarrierTool(AgentTool):
    def __init__(self, state: dict):
        super().__init__(
            name="host_cmd", label="Host cmd", description="Exclusive host tool",
            execution_mode="sequential", mutates_workspace=True,
            requires_workspace=True, requires_host_execution=True,
            parameters={"type": "object", "properties": {"tag": {"type": "string"}}, "required": ["tag"]},
        )
        self.state = state

    async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
        tag = params["tag"]
        self.state["trace"].append(("start", tag, "*"))
        self.state["trace"].append(("end", tag, "*"))
        return AgentToolResult([TextContent("cmd-ok")])


class PathWriteLocksAndBatchCommitTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_files_write_concurrently_and_batch_commit(self):
        state = {
            "active": 0, "peak": 0, "trace": [],
            "started": {t: asyncio.Event() for t in ("a", "b", "c")},
            "ended": {t: asyncio.Event() for t in ("a", "b", "c")},
            "gates": {t: asyncio.Event() for t in ("a", "b", "c")},
        }
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(_ControlledWriteTool(state))
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=3, gates=())

        with tempfile.TemporaryDirectory() as directory:
            ctx = ToolContext(workspace=Path(directory), session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "cwrite", {"path": "a.txt", "tag": "a"}),
                ToolCall("c2", "cwrite", {"path": "b.txt", "tag": "b"}),
                ToolCall("c3", "cwrite", {"path": "c.txt", "tag": "c"}),
            ]
            task = asyncio.create_task(
                scheduler.execute_batch(calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None)
            )
            await asyncio.wait_for(asyncio.gather(
                state["started"]["a"].wait(),
                state["started"]["b"].wait(),
                state["started"]["c"].wait(),
            ), 2)
            self.assertEqual(state["peak"], 3, "Distinct file writes should execute concurrently")
            # Finish b and c before a so all three are ready when a finishes -> single batch commit!
            state["gates"]["b"].set()
            state["gates"]["c"].set()
            await asyncio.wait_for(asyncio.gather(state["ended"]["b"].wait(), state["ended"]["c"].wait()), 2)
            state["gates"]["a"].set()
            batch = await asyncio.wait_for(task, 2)

        self.assertEqual(runs.all_committed, ["c1", "c2", "c3"])
        self.assertEqual([m.tool_call_id for m in batch.messages], ["c1", "c2", "c3"])
        self.assertTrue(any(len(chunk) >= 2 for chunk in runs.batch_commits),
                        f"Expected batch DB commit for ready outcomes, got single={runs.single_commits}, batch={runs.batch_commits}")

    async def test_same_path_writes_serialize_in_call_index_order_with_real_file_tools(self):
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(ReadFileTool())
        registry.register(WriteFileTool())
        registry.register(EditFileTool())
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=4, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "write_file", {"path": "same.py", "content": "x = 1\n"}),
                ToolCall("c2", "write_file", {"path": "other.py", "content": "y = 2\n"}),
                ToolCall("c3", "edit_file", {"path": "same.py", "old_text": "x = 1", "new_text": "x = 42"}),
            ]
            batch = await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
            self.assertFalse(any(r.is_error for r in batch.results), [r.content for r in batch.results])
            self.assertEqual((root / "same.py").read_text(), "x = 42\n")
            self.assertEqual((root / "other.py").read_text(), "y = 2\n")
            self.assertEqual(runs.all_committed, ["c1", "c2", "c3"])

    async def test_apply_patch_locks_all_involved_paths(self):
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(WriteFileTool())
        registry.register(EditFileTool())
        registry.register(ApplyPatchTool())
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=4, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.txt").write_text("alpha\n")
            (root / "b.txt").write_text("beta\n")
            patch_text = (
                "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-alpha\n+ALPHA\n"
                "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-beta\n+BETA\n"
            )
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "apply_patch", {"patch": patch_text}),
                ToolCall("c2", "edit_file", {"path": "b.txt", "old_text": "BETA", "new_text": "BETA2"}),
                ToolCall("c3", "write_file", {"path": "c.txt", "content": "gamma\n"}),
            ]
            batch = await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
            self.assertFalse(any(r.is_error for r in batch.results), [r.content for r in batch.results])
            self.assertEqual((root / "a.txt").read_text(), "ALPHA\n")
            self.assertEqual((root / "b.txt").read_text(), "BETA2\n")
            self.assertEqual((root / "c.txt").read_text(), "gamma\n")

    async def test_host_command_stays_exclusive_barrier(self):
        state = {
            "active": 0, "peak": 0, "trace": [],
            "started": {}, "ended": {}, "gates": {},
        }
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(_ControlledWriteTool(state))
        registry.register(_HostBarrierTool(state))
        executor = ToolExecutor(registry, allow_host_commands=True)
        scheduler = ToolScheduler(runs, max_concurrency=4, gates=())

        with tempfile.TemporaryDirectory() as directory:
            ctx = ToolContext(workspace=Path(directory), session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "cwrite", {"path": "a.txt", "tag": "a"}),
                ToolCall("c2", "host_cmd", {"tag": "cmd"}),
                ToolCall("c3", "cwrite", {"path": "b.txt", "tag": "b"}),
            ]
            await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
        t = state["trace"]
        self.assertLess(t.index(("end", "a", "a.txt")), t.index(("start", "cmd", "*")))
        self.assertLess(t.index(("end", "cmd", "*")), t.index(("start", "b", "b.txt")))

    async def test_partial_failure_does_not_abort_independent_concurrent_write(self):
        state = {
            "active": 0, "peak": 0, "trace": [],
            "started": {"a": asyncio.Event(), "b": asyncio.Event()},
            "ended": {"a": asyncio.Event(), "b": asyncio.Event()},
            "gates": {"a": asyncio.Event(), "b": asyncio.Event()},
        }
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(_ControlledWriteTool(state))
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=2, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "cwrite", {"path": "a.txt", "tag": "a", "fail": True}),
                ToolCall("c2", "cwrite", {"path": "b.txt", "tag": "b"}),
            ]
            state["gates"]["a"].set()
            state["gates"]["b"].set()
            batch = await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
            self.assertTrue(batch.results[0].is_error)
            self.assertFalse(batch.results[1].is_error)
            self.assertEqual((root / "b.txt").read_text(), "b")
            self.assertEqual(runs.all_committed, ["c1", "c2"])

    async def test_cancellation_shields_in_flight_write_and_aborts_unstarted(self):
        state = {
            "active": 0, "peak": 0, "trace": [],
            "started": {"a": asyncio.Event(), "b": asyncio.Event()},
            "ended": {"a": asyncio.Event(), "b": asyncio.Event()},
            "gates": {"a": asyncio.Event(), "b": asyncio.Event()},
        }
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(_ControlledWriteTool(state))
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=1, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "cwrite", {"path": "a.txt", "tag": "a"}),
                ToolCall("c2", "cwrite", {"path": "b.txt", "tag": "b"}),
            ]
            task = asyncio.create_task(
                scheduler.execute_batch(calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None)
            )
            await asyncio.wait_for(state["started"]["a"].wait(), 2)
            task.cancel()
            await asyncio.sleep(0.02)
            # In-flight write 'a' is shielded until it completes cleanly.
            self.assertFalse(task.done())
            state["gates"]["a"].set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            self.assertEqual((root / "a.txt").read_text(), "a")
            self.assertFalse(state["started"]["b"].is_set(), "Unstarted write must not run after cancellation")
            self.assertFalse((root / "b.txt").exists())

    async def test_env_flags_fallback_to_serial_writes_and_single_commits(self):
        state = {
            "active": 0, "peak": 0, "trace": [],
            "started": {}, "ended": {}, "gates": {},
        }
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(_ControlledWriteTool(state))
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=4, gates=())

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"CHAGENT_PATH_WRITE_LOCKS": "false", "CHAGENT_BATCH_TOOL_COMMITS": "false"}),
        ):
            ctx = ToolContext(workspace=Path(directory), session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "cwrite", {"path": "a.txt", "tag": "a"}),
                ToolCall("c2", "cwrite", {"path": "b.txt", "tag": "b"}),
            ]
            await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
        self.assertEqual(state["peak"], 1)
        self.assertEqual(runs.batch_commits, [])
        self.assertEqual(runs.single_commits, ["c1", "c2"])

    async def test_real_write_file_tool_executes_distinct_files_concurrently(self):
        """P1-1: Prove real WriteFileTool + FileService + WorkspaceFS.write overlap with a Barrier."""
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(WriteFileTool())
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=3, gates=())

        barrier = threading.Barrier(3, timeout=3.0)
        lock = threading.Lock()
        active = 0
        peak = 0
        real_write = WorkspaceFS.write

        def instrumented_write(self_fs, path, data, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
                return real_write(self_fs, path, data, **kwargs)
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("w1", "write_file", {"path": "a.txt", "content": "alpha"}),
                ToolCall("w2", "write_file", {"path": "b.txt", "content": "beta"}),
                ToolCall("w3", "write_file", {"path": "c.txt", "content": "gamma"}),
            ]
            with patch.object(WorkspaceFS, "write", instrumented_write):
                batch = await scheduler.execute_batch(
                    calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
                )
            self.assertEqual(peak, 3, f"Expected real WriteFileTool concurrency peak=3, got {peak}")
            self.assertFalse(any(r.is_error for r in batch.results))
            self.assertEqual((root / "a.txt").read_text(), "alpha")
            self.assertEqual((root / "b.txt").read_text(), "beta")
            self.assertEqual((root / "c.txt").read_text(), "gamma")

    async def test_real_edit_and_apply_patch_overlap_disjoint_and_serialize_shared(self):
        """P1-1: Real EditFileTool + ApplyPatchTool overlap on disjoint paths, serialize on shared."""
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(EditFileTool())
        registry.register(ApplyPatchTool())
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=3, gates=())

        barrier = threading.Barrier(3, timeout=3.0)
        real_write = WorkspaceFS.write
        reached = 0
        lock = threading.Lock()

        def instrumented_write(self_fs, path, data, **kwargs):
            nonlocal reached
            # Only synchronize the first 3 disjoint file writes (f1, f2, f3)
            rel = "/".join(self_fs.parts(path))
            if rel in {"f1.txt", "f2.txt", "f3.txt"}:
                with lock:
                    reached += 1
                barrier.wait()
            return real_write(self_fs, path, data, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("f1.txt", "f2.txt", "f3.txt", "f4.txt"):
                (root / name).write_text(f"{name}:old\n")
            patch_text = (
                "--- a/f3.txt\n+++ b/f3.txt\n@@ -1 +1 @@\n-f3.txt:old\n+f3.txt:new\n"
                "--- a/f4.txt\n+++ b/f4.txt\n@@ -1 +1 @@\n-f4.txt:old\n+f4.txt:patched\n"
            )
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("e1", "edit_file", {"path": "f1.txt", "old_text": "f1.txt:old", "new_text": "f1.txt:new"}),
                ToolCall("e2", "edit_file", {"path": "f2.txt", "old_text": "f2.txt:old", "new_text": "f2.txt:new"}),
                ToolCall("p1", "apply_patch", {"patch": patch_text}),
                ToolCall("e4", "edit_file", {"path": "f4.txt", "old_text": "f4.txt:patched", "new_text": "f4.txt:final"}),
            ]
            with patch.object(WorkspaceFS, "write", instrumented_write):
                batch = await scheduler.execute_batch(
                    calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
                )
            self.assertFalse(any(r.is_error for r in batch.results), [r.content for r in batch.results])
            self.assertEqual(reached, 3)
            self.assertEqual((root / "f1.txt").read_text(), "f1.txt:new\n")
            self.assertEqual((root / "f2.txt").read_text(), "f2.txt:new\n")
            self.assertEqual((root / "f3.txt").read_text(), "f3.txt:new\n")
            self.assertEqual((root / "f4.txt").read_text(), "f4.txt:final\n")

    async def test_same_path_version_conflict_fails_explicitly(self):
        runs = _BatchTrackingRuns()
        read_tool = ReadFileTool()
        edit_tool = EditFileTool()
        edit_tool.versioned_files = True
        registry = ToolRegistry()
        registry.register(read_tool)
        registry.register(edit_tool)
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=2, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "v.py").write_text("a = 1\nb = 2\n")
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            read_res = await executor.execute(ToolCall("r1", "read_file", {"path": "v.py"}), context=ctx)
            stale_sha = read_res.details["sha256"]
            calls = [
                ToolCall("e1", "edit_file", {"path": "v.py", "old_text": "a = 1", "new_text": "a = 10"}),
                ToolCall("e2", "edit_file", {"path": "v.py", "old_text": "b = 2", "new_text": "b = 20", "expected_sha256": stale_sha}),
            ]
            batch = await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
            self.assertFalse(batch.results[0].is_error)
            self.assertTrue(batch.results[1].is_error)
            self.assertIn("changed", batch.results[1].content[0].text.lower())
            self.assertEqual((root / "v.py").read_text(), "a = 10\nb = 2\n")

    async def test_write_gate_aggregates_batch_and_consumes_per_call(self):
        runs = _BatchTrackingRuns()
        registry = ToolRegistry()
        registry.register(WriteFileTool())
        executor = ToolExecutor(registry)

        class _FakeBroker:
            def __init__(self):
                self.batch_calls = 0
                self.consumed: list[UUID] = []
                self.stale_ids: set[UUID] = set()

            async def request_batch(self, *, run_id, items, signal, budget):
                self.batch_calls += 1
                outcomes = []
                for idx, item in enumerate(items):
                    aid = uuid4()
                    if idx == 0:
                        outcomes.append(ApprovalOutcome(approved=True, reason="approved", message="approved", approval_id=aid, note=""))
                    elif idx == 1:
                        # Approved on card, but stale when consumed
                        self.stale_ids.add(aid)
                        outcomes.append(ApprovalOutcome(approved=True, reason="approved", message="approved", approval_id=aid, note=""))
                    else:
                        outcomes.append(ApprovalOutcome(approved=False, reason="denied", message="denied", approval_id=aid, note="no"))
                return outcomes

            async def consume(self, approval_id, **kwargs):
                self.consumed.append(approval_id)
                return approval_id not in self.stale_ids

        broker = _FakeBroker()
        policy = ApprovalPolicy("untrusted")
        scheduler = ToolScheduler(
            runs, max_concurrency=3, policy=policy, approvals=broker,
            gates=(WriteGate(policy, broker),),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("ok.txt", "stale.txt", "denied.txt"):
                (root / name).write_text("orig")
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("w1", "write_file", {"path": "ok.txt", "content": "ok", "overwrite": True}),
                ToolCall("w2", "write_file", {"path": "stale.txt", "content": "no", "overwrite": True}),
                ToolCall("w3", "write_file", {"path": "denied.txt", "content": "no", "overwrite": True}),
            ]
            batch = await scheduler.execute_batch(
                calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
            )
            self.assertEqual(broker.batch_calls, 1, "WriteGate must aggregate writes into one card")
            self.assertEqual(len(broker.consumed), 2)
            self.assertFalse(batch.results[0].is_error)
            self.assertTrue(batch.results[1].is_error)
            self.assertTrue(batch.results[2].is_error)
            self.assertEqual((root / "ok.txt").read_text(), "ok")
            self.assertEqual((root / "stale.txt").read_text(), "orig")
            self.assertEqual((root / "denied.txt").read_text(), "orig")

    async def test_batch_commit_failure_does_not_replay_executed_write(self):
        class _FailingBatchRuns(_BatchTrackingRuns):
            async def save_tool_results_batch(self, run_id, session_id, items):
                raise RuntimeError("db commit failed")

            async def save_tool_result(self, run_id, session_id, record_id, result, message):
                raise RuntimeError("db commit failed")

        runs = _FailingBatchRuns()
        exec_count = 0

        class _CountingWrite(AgentTool):
            def __init__(self):
                super().__init__(
                    name="count_write", label="cw", description="cw",
                    execution_mode="sequential", mutates_workspace=True, requires_workspace=True,
                    parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                )

            async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
                nonlocal exec_count
                exec_count += 1
                (context.workspace / params["path"]).write_text("written")
                return AgentToolResult([TextContent("ok")], details={"path": params["path"]})

        registry = ToolRegistry()
        registry.register(_CountingWrite())
        executor = ToolExecutor(registry)
        scheduler = ToolScheduler(runs, max_concurrency=2, gates=())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctx = ToolContext(workspace=root, session_id=uuid4(), run_id=uuid4())
            calls = [
                ToolCall("c1", "count_write", {"path": "a.txt"}),
                ToolCall("c2", "count_write", {"path": "b.txt"}),
            ]
            with self.assertRaises(RuntimeError):
                await scheduler.execute_batch(
                    calls, context=ctx, model_call_id=uuid4(), executor=executor, on_committed=lambda _: None
                )
            self.assertLessEqual(exec_count, 2, "DB commit failure must never replay already-executed writes")

    def test_exclusive_file_service_rename_waits_for_path_write(self):
        """Exclusive @coordinated ops (rename) never race with in-flight path-level writes."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "other.txt").write_text("orig")
            fs = FileService(root)
            entered = threading.Event()
            release = threading.Event()
            rename_started = threading.Event()
            rename_done = threading.Event()
            real_write = WorkspaceFS.write

            def slow_write(self_fs, path, data, **kwargs):
                entered.set()
                release.wait(timeout=3.0)
                return real_write(self_fs, path, data, **kwargs)

            def run_rename():
                with fs.parent("other.txt") as (p, n):
                    ident = fs.token(fs.object_info(p, n))
                rename_started.set()
                fs.rename("other.txt", "renamed.txt", ident)
                rename_done.set()

            with patch.object(WorkspaceFS, "write", slow_write):
                t_write = threading.Thread(target=lambda: fs.write("a.txt", b"hello"))
                t_write.start()
                self.assertTrue(entered.wait(timeout=2.0))
                t_rename = threading.Thread(target=run_rename)
                t_rename.start()
                self.assertTrue(rename_started.wait(timeout=2.0))
                self.assertFalse(rename_done.wait(timeout=0.05), "Exclusive rename must wait for in-flight path write")
                release.set()
                t_write.join(timeout=3.0)
                t_rename.join(timeout=3.0)
            self.assertTrue(rename_done.is_set())
            self.assertTrue((root / "a.txt").exists())
            self.assertTrue((root / "renamed.txt").exists())


@unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
class PostgresBatchCommitAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.config import Settings
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate
        from chagent.storage.repositories import ConversationRepository, RunRepository

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        self.schema = "chagent_m3_pg_" + uuid4().hex
        self.admin = await AsyncConnection.connect(os.environ["CHAGENT_TEST_DATABASE_URL"], autocommit=True)
        self.addAsyncCleanup(self.admin.close)
        await self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))

        async def drop():
            await self.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

        self.addAsyncCleanup(drop)
        self.database = Database(Settings(database_url=make_conninfo(
            os.environ["CHAGENT_TEST_DATABASE_URL"], options=f"-c search_path={self.schema}")))
        self.addAsyncCleanup(self.database.close)
        await self.database.connect()
        await migrate(self.database)
        self.conversations = ConversationRepository(self.database)
        self.runs = RunRepository(self.database)
        self.session = await self.conversations.create_session(self.workspace)

    async def test_batch_commit_atomicity_rollback_reap_and_recovery_note(self):
        from chagent.context.builder import BasicContextBuilder
        from chagent.domain.messages import UserMessage
        from chagent.domain.recovery import build_recovery_note
        from chagent.models.base import Model
        from chagent.storage.repositories import RunOwnershipLost

        run_id = await self.runs.begin(self.session, UserMessage("batch test", timestamp=1))
        history = await self.conversations.messages(self.session, current_run=run_id)
        model = Model(id="test", api="fake", provider="fake", context_window=100_000, max_tokens=4096)
        built = await BasicContextBuilder().build(history, model, [])
        model_call_id = await self.runs.start_model_call(run_id, 0, built)
        calls = [
            ToolCall("b1", "write_file", {"path": "a.txt", "content": "a"}),
            ToolCall("b2", "write_file", {"path": "b.txt", "content": "b"}),
        ]
        ids = await self.runs.queue_tool_calls(run_id, model_call_id, calls)
        for call, tid in zip(calls, ids):
            await self.runs.start_tool_call(run_id, model_call_id, call, record_id=tid)

        # Simulate ownership loss -> batch commit must reject atomically with zero partial writes.
        saved_owner = self.database.run_owners.pop(run_id)
        items = [
            (
                ids[0],
                AgentToolResult([TextContent("ok a")], details={"path": "a.txt"}),
                ToolResultMessage("b1", "write_file", [TextContent("ok a")], False, 1),
            ),
            (
                ids[1],
                AgentToolResult([TextContent("ok b")], details={"path": "b.txt"}),
                ToolResultMessage("b2", "write_file", [TextContent("ok b")], False, 2),
            ),
        ]
        with self.assertRaises(RunOwnershipLost):
            await self.runs.save_tool_results_batch(run_id, self.session, items)

        # Expire lease and reap -> running tool_calls become 'unknown' and feed recovery_note.
        async with self.database.connection() as conn:
            await conn.execute("UPDATE runs SET lease_expires_at = clock_timestamp() - interval '5 seconds' WHERE id = %s", (run_id,))
        reaped = await self.runs.reap_expired()
        self.assertIn(run_id, reaped)

        async with self.database.connection() as conn:
            cur = await conn.execute("SELECT call_id, status FROM tool_calls WHERE run_id = %s ORDER BY call_index", (run_id,))
            rows = await cur.fetchall()
        self.assertEqual([(r["call_id"], r["status"]) for r in rows], [("b1", "unknown"), ("b2", "unknown")])

        next_run = await self.runs.begin(self.session, UserMessage("continue", timestamp=2))
        facts = await self.runs.recovery_facts(self.session, current_run=next_run)
        self.assertEqual(len(facts), 2)
        self.assertTrue(all(not f.confirmed for f in facts))
        note = build_recovery_note(facts)
        self.assertIsNotNone(note)
        self.assertEqual(note.fact_count, 2)

        # Verify happy-path save_tool_results_batch on next_run commits both in one transaction.
        self.database.run_owners[run_id] = saved_owner
        mc2 = await self.runs.start_model_call(next_run, 0, built)
        ids2 = await self.runs.queue_tool_calls(next_run, mc2, calls)
        for call, tid in zip(calls, ids2):
            await self.runs.start_tool_call(next_run, mc2, call, record_id=tid)
        records = await self.runs.save_tool_results_batch(
            next_run, self.session,
            [
                (ids2[0], AgentToolResult([TextContent("ok a")], details={"path": "a.txt"}),
                 ToolResultMessage("b1", "write_file", [TextContent("ok a")], False, 1)),
                (ids2[1], AgentToolResult([TextContent("ok b")], details={"path": "b.txt"}),
                 ToolResultMessage("b2", "write_file", [TextContent("ok b")], False, 2)),
            ],
        )
        self.assertEqual([r.message.tool_call_id for r in records], ["b1", "b2"])
        self.assertLess(records[0].sequence, records[1].sequence)
        events = await self.runs.events(next_run)
        completed_events = [e["payload"]["tool_call_id"] for e in events if e["type"] == "tool_completed"]
        self.assertEqual(completed_events, ["b1", "b2"])


if __name__ == "__main__":
    unittest.main()
