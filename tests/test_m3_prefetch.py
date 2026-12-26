"""M3-1 tests: streaming tool prefetch for leading read-only parallel calls."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from chagent.agent.runner import AgentRunner, RunFailedError
from chagent.context.builder import BasicContextBuilder
from chagent.domain.messages import AssistantMessage, TextContent, ToolCall, ToolResultMessage, UserMessage
from chagent.domain.runs import StoredMessage
from chagent.domain.sessions import Session
from chagent.models.base import Model
from chagent.models.events import DoneEvent, ErrorEvent, StartEvent, ToolCallEndEvent
from chagent.tools.base import AgentTool, AgentToolResult
from chagent.tools.executor import ToolExecutor
from chagent.tools.registry import ToolRegistry
from chagent.tools.scheduler import ToolScheduler


class _FakeConversations:
    def __init__(self, session: Session):
        self.session = session
        self._messages: list[StoredMessage] = []

    async def get_session(self, session_id: UUID) -> Session:
        return self.session

    async def messages(self, session_id: UUID, **kwargs) -> list[StoredMessage]:
        return list(self._messages)

    async def task_state(self, session_id: UUID):
        return None

    async def append(self, session_id: UUID, run_id: UUID, message) -> StoredMessage:
        record = StoredMessage(uuid4(), len(self._messages) + 1, message, run_id)
        self._messages.append(record)
        return record


class _FakeRuns:
    def __init__(self, conversations: _FakeConversations):
        self.conversations = conversations
        self.database = SimpleNamespace(run_owners={})
        self.events: list[tuple[str, dict]] = []
        self.committed_call_ids: list[str] = []
        self.run_statuses: dict[UUID, str] = {}

    async def begin(self, session_id: UUID, message: UserMessage | None, *, supersede_from=None) -> UUID:
        run_id = uuid4()
        self.run_statuses[run_id] = "running"
        if message is not None:
            await self.conversations.append(session_id, run_id, message)
        return run_id

    async def get(self, run_id: UUID):
        status = self.run_statuses.get(run_id)
        return {"id": run_id, "status": status} if status else None

    async def event(self, run_id: UUID, kind: str, payload: dict) -> None:
        self.events.append((kind, payload))

    async def emit(self, run_id: UUID, kind: str, payload: dict) -> None:
        self.events.append((kind, payload))

    async def flush_events(self, run_id: UUID) -> None:
        return None

    async def close_events(self, run_id: UUID) -> None:
        return None

    def event_failure(self, run_id: UUID) -> asyncio.Future:
        return asyncio.get_running_loop().create_future()

    async def heartbeat(self, run_id: UUID, lease_seconds: float = 30) -> None:
        return None

    async def reap_expired(self, *, limit: int = 100) -> list[UUID]:
        return []

    async def recovery_facts(self, session_id: UUID, *, current_run: UUID, limit: int = 64):
        return []

    async def start_model_call(self, run_id: UUID, iteration: int, built) -> UUID:
        return uuid4()

    async def save_response(self, run_id: UUID, session_id: UUID, model_call_id: UUID, message: AssistantMessage) -> StoredMessage:
        return await self.conversations.append(session_id, run_id, message)

    async def queue_tool_calls(self, run_id: UUID, model_call_id: UUID, calls: list[ToolCall]) -> list[UUID]:
        return [uuid4() for _ in calls]

    async def call_attempts(self, identities: list[UUID]) -> dict[UUID, int]:
        return {tid: 1 for tid in identities}

    async def start_tool_call(self, run_id: UUID, model_call_id: UUID, call: ToolCall, *, record_id: UUID) -> UUID:
        return record_id

    async def save_tool_result(self, run_id: UUID, session_id: UUID, record_id: UUID, result: AgentToolResult, message: ToolResultMessage) -> StoredMessage:
        self.committed_call_ids.append(message.tool_call_id)
        return await self.conversations.append(session_id, run_id, message)

    async def finish(self, run_id: UUID, status: str, error=None, *, end_reason=None, on_completed=None) -> None:
        self.run_statuses[run_id] = status
        self.events.append((f"run_{status}", {"error": error, "end_reason": end_reason}))


class _ProbeReadTool(AgentTool):
    def __init__(self, log: list, started: dict[str, asyncio.Event], gates: dict[str, asyncio.Event]):
        super().__init__(
            name="probe_read", label="Probe read", description="Read-only probe",
            execution_mode="parallel", mutates_workspace=False,
            parameters={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
        )
        self.log = log
        self.started = started
        self.gates = gates
        self.cancelled: list[str] = []

    async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
        key = params["key"]
        self.log.append(("start", "read", key))
        if key in self.started:
            self.started[key].set()
        try:
            if key in self.gates:
                await self.gates[key].wait()
            return AgentToolResult([TextContent(f"read:{key}")])
        except asyncio.CancelledError:
            self.cancelled.append(key)
            raise
        finally:
            self.log.append(("end", "read", key))


class _ProbeWriteTool(AgentTool):
    def __init__(self, log: list):
        super().__init__(
            name="probe_write", label="Probe write", description="Mutating probe",
            execution_mode="sequential", mutates_workspace=True,
            parameters={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
        )
        self.log = log

    async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
        key = params["key"]
        self.log.append(("start", "write", key))
        self.log.append(("end", "write", key))
        return AgentToolResult([TextContent(f"write:{key}")])


class StreamingPrefetchTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self, workspace: Path, client, read_tool, write_tool=None):
        now = datetime.now(timezone.utc)
        session = Session(id=uuid4(), workspace_id=uuid4(), workspace=workspace, title="t", created_at=now, updated_at=now)
        conversations = _FakeConversations(session)
        runs = _FakeRuns(conversations)
        registry = ToolRegistry()
        registry.register(read_tool)
        if write_tool is not None:
            registry.register(write_tool)
        executor = ToolExecutor(registry)
        model = Model(id="test", api="fake", provider="fake", context_window=100_000, max_tokens=4096)
        runner = AgentRunner(model, client, BasicContextBuilder(), executor, conversations, runs, max_tool_concurrency=4)
        runner.scheduler = ToolScheduler(runs, max_concurrency=4, gates=())
        return runner, session, runs

    async def test_leading_reads_prefetch_during_stream_and_stop_at_write(self):
        log: list = []
        started = {"r1": asyncio.Event(), "r2": asyncio.Event(), "r3": asyncio.Event()}
        gates = {"r1": asyncio.Event(), "r2": asyncio.Event(), "r3": asyncio.Event()}
        read_tool = _ProbeReadTool(log, started, gates)
        write_tool = _ProbeWriteTool(log)

        r1_started_before_done = False
        r2_started_before_done = False
        r3_started_before_done = False
        write_started_before_done = False

        class _StreamClient:
            def __init__(self):
                self.turn = 0

            async def stream(self, request):
                nonlocal r1_started_before_done, r2_started_before_done, r3_started_before_done, write_started_before_done
                self.turn += 1
                yield StartEvent(AssistantMessage([], "fake", "test", "test", 0, "pending"))
                if self.turn == 1:
                    calls = [
                        ToolCall("c1", "probe_read", {"key": "r1"}),
                        ToolCall("c2", "probe_read", {"key": "r2"}),
                        ToolCall("c3", "probe_write", {"key": "w1"}),
                        ToolCall("c4", "probe_read", {"key": "r3"}),
                    ]
                    partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                    for idx, call in enumerate(calls):
                        yield ToolCallEndEvent(idx, call, partial)
                    await asyncio.wait_for(asyncio.gather(started["r1"].wait(), started["r2"].wait()), 2)
                    r1_started_before_done = started["r1"].is_set()
                    r2_started_before_done = started["r2"].is_set()
                    r3_started_before_done = started["r3"].is_set()
                    write_started_before_done = ("start", "write", "w1") in log
                    # Release r2 before r1 to verify call_index commit ordering.
                    gates["r2"].set()
                    await asyncio.sleep(0.02)
                    gates["r1"].set()
                    gates["r3"].set()
                    yield DoneEvent("toolUse", AssistantMessage(calls, "fake", "test", "test", 0, "toolUse"))
                else:
                    yield DoneEvent("stop", AssistantMessage([TextContent("all done")], "fake", "test", "test", 0, "stop"))

        with tempfile.TemporaryDirectory() as directory:
            runner, session, runs = self._setup(Path(directory), _StreamClient(), read_tool, write_tool)
            await runner.run(session.id, "mixed batch")

        self.assertTrue(r1_started_before_done)
        self.assertTrue(r2_started_before_done)
        self.assertFalse(r3_started_before_done, "Reads after a write must not prefetch")
        self.assertFalse(write_started_before_done, "Writes must never prefetch")
        # Each tool executed exactly once (prefetched results were reused, not re-run).
        self.assertEqual(log.count(("start", "read", "r1")), 1)
        self.assertEqual(log.count(("start", "read", "r2")), 1)
        self.assertEqual(log.count(("start", "write", "w1")), 1)
        self.assertEqual(log.count(("start", "read", "r3")), 1)
        # Write barrier preserved: r1/r2 end before w1 starts, w1 ends before r3 starts.
        self.assertLess(log.index(("end", "read", "r1")), log.index(("start", "write", "w1")))
        self.assertLess(log.index(("end", "read", "r2")), log.index(("start", "write", "w1")))
        self.assertLess(log.index(("end", "write", "w1")), log.index(("start", "read", "r3")))
        # Commit order matches original call_index order.
        self.assertEqual(runs.committed_call_ids, ["c1", "c2", "c3", "c4"])

    async def test_truncated_stream_cancels_and_cleans_prefetched_tasks(self):
        log: list = []
        started = {"r1": asyncio.Event()}
        gates = {"r1": asyncio.Event()}  # never set -> blocks until cancelled
        read_tool = _ProbeReadTool(log, started, gates)

        class _TruncatedClient:
            async def stream(self, request):
                partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                yield StartEvent(partial)
                yield ToolCallEndEvent(0, ToolCall("c1", "probe_read", {"key": "r1"}), partial)
                await asyncio.wait_for(started["r1"].wait(), 2)
                yield ErrorEvent("error", AssistantMessage([], "fake", "test", "test", 0, "error", "stream dropped"))

        with tempfile.TemporaryDirectory() as directory:
            runner, session, _ = self._setup(Path(directory), _TruncatedClient(), read_tool)
            with self.assertRaises(RunFailedError):
                await runner.run(session.id, "truncated")

        self.assertEqual(read_tool.cancelled, ["r1"])
        self.assertIn(("end", "read", "r1"), log)

    async def test_env_flag_disables_streaming_prefetch(self):
        log: list = []
        started = {"r1": asyncio.Event()}
        gates = {"r1": asyncio.Event()}
        gates["r1"].set()
        read_tool = _ProbeReadTool(log, started, gates)
        started_during_stream = False

        class _StreamClient:
            def __init__(self):
                self.turn = 0

            async def stream(self, request):
                nonlocal started_during_stream
                self.turn += 1
                yield StartEvent(AssistantMessage([], "fake", "test", "test", 0, "pending"))
                if self.turn == 1:
                    call = ToolCall("c1", "probe_read", {"key": "r1"})
                    partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                    yield ToolCallEndEvent(0, call, partial)
                    await asyncio.sleep(0.02)
                    started_during_stream = started["r1"].is_set()
                    yield DoneEvent("toolUse", AssistantMessage([call], "fake", "test", "test", 0, "toolUse"))
                else:
                    yield DoneEvent("stop", AssistantMessage([TextContent("ok")], "fake", "test", "test", 0, "stop"))

        with tempfile.TemporaryDirectory() as directory:
            runner, session, _ = self._setup(Path(directory), _StreamClient(), read_tool)
            with patch.dict(os.environ, {"CHAGENT_STREAMING_PREFETCH": "false"}):
                await runner.run(session.id, "disabled prefetch")

        self.assertFalse(started_during_stream)
        self.assertEqual(log.count(("start", "read", "r1")), 1)

    async def test_arguments_error_is_not_prefetched_and_matches_disabled_behavior(self):
        """P2-4: Malformed JSON arguments must never be speculatively executed."""
        results_by_mode = {}
        for mode in ("true", "false"):
            log: list = []
            read_tool = _ProbeReadTool(log, {}, {})
            bad_call = ToolCall("c-bad", "probe_read", {}, arguments_error="Invalid JSON arguments: trailing comma")

            class _BadArgClient:
                def __init__(self):
                    self.turn = 0

                async def stream(self, request):
                    self.turn += 1
                    partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                    yield StartEvent(partial)
                    if self.turn == 1:
                        yield ToolCallEndEvent(0, bad_call, partial)
                        yield DoneEvent("toolUse", AssistantMessage([bad_call], "fake", "test", "test", 0, "toolUse"))
                    else:
                        yield DoneEvent("stop", AssistantMessage([TextContent("handled")], "fake", "test", "test", 0, "stop"))

            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CHAGENT_STREAMING_PREFETCH": mode}):
                runner, session, runs = self._setup(Path(directory), _BadArgClient(), read_tool)
                await runner.run(session.id, "bad args")
                tool_msgs = [m.message for m in runner.conversations._messages if isinstance(m.message, ToolResultMessage)]
                self.assertEqual(len(tool_msgs), 1)
                self.assertTrue(tool_msgs[0].is_error)
                self.assertEqual(log, [], f"Malformed call must never execute when prefetch={mode}")
                results_by_mode[mode] = (tool_msgs[0].is_error, tool_msgs[0].content[0].text)
        self.assertEqual(results_by_mode["true"], results_by_mode["false"])

    async def test_mismatched_done_arguments_discard_prefetched_task(self):
        """P2-4: If final DoneEvent arguments differ from ToolCallEndEvent, discard prefetch and run final call."""
        log: list = []
        started = {"old": asyncio.Event()}
        gates = {"old": asyncio.Event(), "new": asyncio.Event()}
        gates["old"].set()
        gates["new"].set()
        read_tool = _ProbeReadTool(log, started, gates)

        class _MismatchClient:
            def __init__(self):
                self.turn = 0

            async def stream(self, request):
                self.turn += 1
                partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                yield StartEvent(partial)
                if self.turn == 1:
                    yield ToolCallEndEvent(0, ToolCall("c1", "probe_read", {"key": "old"}), partial)
                    await asyncio.wait_for(started["old"].wait(), 2)
                    final_call = ToolCall("c1", "probe_read", {"key": "new"})
                    yield DoneEvent("toolUse", AssistantMessage([final_call], "fake", "test", "test", 0, "toolUse"))
                else:
                    yield DoneEvent("stop", AssistantMessage([TextContent("ok")], "fake", "test", "test", 0, "stop"))

        with tempfile.TemporaryDirectory() as directory:
            runner, session, _ = self._setup(Path(directory), _MismatchClient(), read_tool)
            await runner.run(session.id, "mismatch")
            tool_msgs = [m.message for m in runner.conversations._messages if isinstance(m.message, ToolResultMessage)]
            self.assertEqual(tool_msgs[0].content[0].text, "read:new")

    async def test_queue_and_manifest_failures_clean_up_prefetched_tasks_and_locks(self):
        """P2-5: Failures in queue_tool_calls or _ensure_manifest_before must cancel & drain prefetched tasks."""
        for fail_stage in ("queue_tool_calls", "call_attempts", "manifest_before"):
            with self.subTest(stage=fail_stage):
                log: list = []
                started = {"r1": asyncio.Event()}
                gates = {"r1": asyncio.Event()}  # never set -> blocks until cancelled
                read_tool = _ProbeReadTool(log, started, gates)
                write_tool = _ProbeWriteTool(log)

                class _StreamClient:
                    async def stream(self, request):
                        partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                        yield StartEvent(partial)
                        calls = [
                            ToolCall("c1", "probe_read", {"key": "r1"}),
                            ToolCall("c2", "probe_write", {"key": "w1"}),
                        ]
                        yield ToolCallEndEvent(0, calls[0], partial)
                        await asyncio.wait_for(started["r1"].wait(), 2)
                        yield DoneEvent("toolUse", AssistantMessage(calls, "fake", "test", "test", 0, "toolUse"))

                with tempfile.TemporaryDirectory() as directory:
                    runner, session, runs = self._setup(Path(directory), _StreamClient(), read_tool, write_tool)
                    if fail_stage == "queue_tool_calls":
                        async def boom(*a, **kw):
                            raise RuntimeError("queue failed")
                        runs.queue_tool_calls = boom
                    elif fail_stage == "call_attempts":
                        async def boom(*a, **kw):
                            raise RuntimeError("attempts failed")
                        runs.call_attempts = boom
                    else:
                        called_once = False
                        real_ensure = runner._ensure_manifest_before

                        async def boom(*a, **kw):
                            nonlocal called_once
                            if not called_once:
                                called_once = True
                                raise RuntimeError("manifest failed")
                            return await real_ensure(*a, **kw)
                        runner._ensure_manifest_before = boom

                    with self.assertRaises(RunFailedError):
                        await runner.run(session.id, f"fail-{fail_stage}")

                    self.assertEqual(read_tool.cancelled, ["r1"], f"Prefetch leaked on {fail_stage}")
                    self.assertEqual(runner.scheduler._gates, {}, f"Workspace gate leaked on {fail_stage}")
                    self.assertEqual(runner.scheduler._slots._value, 4, f"Semaphore slot leaked on {fail_stage}")

    async def test_cancel_mid_stream_and_pre_consume_leave_no_fake_results_or_leaks(self):
        """P2-3: Cancelling mid-stream or after prefetch finished (before consume) leaves zero leaks or fake results."""
        # Case A: Cancel mid-stream while prefetch is blocked.
        log_a: list = []
        started_a = {"r1": asyncio.Event()}
        gates_a = {"r1": asyncio.Event()}
        read_a = _ProbeReadTool(log_a, started_a, gates_a)

        class _SlowStreamClient:
            async def stream(self, request):
                partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                yield StartEvent(partial)
                yield ToolCallEndEvent(0, ToolCall("c1", "probe_read", {"key": "r1"}), partial)
                await asyncio.wait_for(started_a["r1"].wait(), 2)
                await asyncio.Event().wait()  # stream stays open until cancelled

        with tempfile.TemporaryDirectory() as directory:
            runner, session, runs = self._setup(Path(directory), _SlowStreamClient(), read_a)
            task = asyncio.create_task(runner.run(session.id, "cancel mid-stream"))
            await asyncio.wait_for(started_a["r1"].wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(read_a.cancelled, ["r1"])
            self.assertEqual(runs.committed_call_ids, [])
            self.assertEqual(runner.scheduler._gates, {})
            self.assertEqual(runner.scheduler._slots._value, 4)

        # Case B: Prefetch finishes before DoneEvent, then run is cancelled before queue_tool_calls.
        log_b: list = []
        started_b = {"r1": asyncio.Event()}
        gates_b = {"r1": asyncio.Event()}
        gates_b["r1"].set()
        read_b = _ProbeReadTool(log_b, started_b, gates_b)
        response_saved = asyncio.Event()
        proceed_queue = asyncio.Event()

        class _DoneStreamClient:
            async def stream(self, request):
                partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                call = ToolCall("c1", "probe_read", {"key": "r1"})
                yield StartEvent(partial)
                yield ToolCallEndEvent(0, call, partial)
                await asyncio.wait_for(started_b["r1"].wait(), 2)
                await asyncio.sleep(0.02)  # allow prefetch to finish completely
                yield DoneEvent("toolUse", AssistantMessage([call], "fake", "test", "test", 0, "toolUse"))

        with tempfile.TemporaryDirectory() as directory:
            runner, session, runs = self._setup(Path(directory), _DoneStreamClient(), read_b)
            real_queue = runs.queue_tool_calls

            async def blocking_queue(*a, **kw):
                response_saved.set()
                await proceed_queue.wait()
                return await real_queue(*a, **kw)

            runs.queue_tool_calls = blocking_queue
            task = asyncio.create_task(runner.run(session.id, "cancel pre-queue"))
            await asyncio.wait_for(response_saved.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(runs.committed_call_ids, [])
            self.assertEqual(runner.scheduler._gates, {})
            self.assertEqual(runner.scheduler._slots._value, 4)


@unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
class PostgresPrefetchCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.config import Settings
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        self.schema = "chagent_m3_prefetch_pg_" + uuid4().hex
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

    async def test_pre_persistence_prefetch_cancel_produces_no_fake_tool_calls_and_allows_continuation(self):
        from chagent.bootstrap import create_demo_runner
        from chagent.domain.memories import MemoryPolicy
        from chagent.storage.repositories import RunRepository
        from chagent.tools.echo import EchoTool

        runner = create_demo_runner(self.database, memory_policy=MemoryPolicy(enabled=False))
        session = await runner.conversations.create_session(self.workspace)
        started = asyncio.Event()

        class _BlockingEcho(EchoTool):
            async def execute(self, *args, **kwargs):
                started.set()
                await asyncio.Event().wait()

        class _OpenStreamClient:
            async def stream(self, request):
                partial = AssistantMessage([], "fake", "test", "test", 0, "pending")
                yield StartEvent(partial)
                yield ToolCallEndEvent(0, ToolCall("c1", "echo", {"text": "hi"}), partial)
                await asyncio.Event().wait()

        registry = ToolRegistry()
        registry.register(_BlockingEcho())
        runner.tools = ToolExecutor(registry)
        runner.client = _OpenStreamClient()

        with patch.dict(os.environ, {"CHAGENT_STREAMING_PREFETCH": "true"}):
            task = asyncio.create_task(runner.run(session, "cancel during prefetch"))
            await asyncio.wait_for(started.wait(), 5)
            async with self.database.connection() as conn:
                cur = await conn.execute("SELECT id FROM runs WHERE session_id = %s", (session,))
                run_id = (await cur.fetchone())["id"]
            self.assertTrue(runner.cancel(run_id))
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual((await RunRepository(self.database).get(run_id))["status"], "cancelled")
        async with self.database.connection() as conn:
            cur = await conn.execute("SELECT count(*) AS cnt FROM tool_calls WHERE run_id = %s", (run_id,))
            self.assertEqual((await cur.fetchone())["cnt"], 0, "Pre-persistence prefetch cancel must not create fake tool_calls")
        # Session remains usable for subsequent runs.
        res = await create_demo_runner(self.database, memory_policy=MemoryPolicy(enabled=False)).run(session, "after cancel")
        self.assertIsNotNone(res.run_id)


if __name__ == "__main__":
    unittest.main()
