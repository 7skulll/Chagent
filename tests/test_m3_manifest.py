"""M3-3 tests: incremental workspace manifest and async before-snapshot."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from chagent.agent.runner import AgentRunner
from chagent.context.builder import BasicContextBuilder
from chagent.domain.messages import AssistantMessage, TextContent, ToolCall, UserMessage
from chagent.domain.runs import StoredMessage
from chagent.domain.sessions import Session
from chagent.models.base import Model
from chagent.models.events import DoneEvent, StartEvent
from chagent.tools.base import AgentTool, AgentToolResult
from chagent.tools.executor import ToolExecutor
from chagent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from chagent.tools.patch import ApplyPatchTool
from chagent.tools.registry import ToolRegistry
from chagent.tools.scheduler import ToolScheduler
from chagent.workspace_manifest import ManifestCache, diff, snapshot, snapshot_incremental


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
        self.tool_statuses: dict[UUID, str] = {}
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
        ids = [uuid4() for _ in calls]
        for tid in ids:
            self.tool_statuses[tid] = "queued"
        return ids

    async def call_attempts(self, identities: list[UUID]) -> dict[UUID, int]:
        return {tid: 1 for tid in identities}

    async def start_tool_call(self, run_id: UUID, model_call_id: UUID, call: ToolCall, *, record_id: UUID) -> UUID:
        self.tool_statuses[record_id] = "running"
        return record_id

    async def save_tool_result(self, run_id: UUID, session_id: UUID, record_id: UUID, result: AgentToolResult, message) -> StoredMessage:
        self.tool_statuses[record_id] = "failed" if result.is_error else "completed"
        return await self.conversations.append(session_id, run_id, message)

    async def finish(self, run_id: UUID, status: str, error=None, *, end_reason=None, on_completed=None) -> None:
        self.run_statuses[run_id] = status
        self.events.append((f"run_{status}", {"error": error, "end_reason": end_reason}))


class _ScriptedClient:
    def __init__(self, turns: list[list]):
        self.turns = list(turns)
        self.index = 0

    async def stream(self, request):
        content = self.turns[self.index]
        self.index += 1
        stop = "toolUse" if any(isinstance(block, ToolCall) for block in content) else "stop"
        msg = AssistantMessage(content, "fake", "test", "test", 0, stop)
        yield StartEvent(AssistantMessage([], "fake", "test", "test", 0, "pending"))
        yield DoneEvent(stop, msg)


class _DummyCommandTool(AgentTool):
    def __init__(self):
        super().__init__(
            name="dummy_cmd", label="Dummy command", description="Writes a file via host exec.",
            parameters={"type": "object", "properties": {"filename": {"type": "string"}}, "required": ["filename"]},
            requires_workspace=True, requires_host_execution=True, mutates_workspace=True,
        )

    async def execute(self, tool_call_id, params, signal=None, on_update=None, *, context=None):
        (context.workspace / params["filename"]).write_text("from-cmd")
        return AgentToolResult([TextContent("ok")], details={"exit_code": 0})


class SnapshotIncrementalTests(unittest.TestCase):
    def test_parity_with_full_snapshot_for_add_modify_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "keep.txt").write_text("same")
            (root / "mod.txt").write_text("old")
            (root / "del.txt").write_text("bye")
            cache = ManifestCache()
            before = snapshot(root, cache)

            (root / "mod.txt").write_text("new-content")
            (root / "del.txt").unlink()
            (root / "sub").mkdir()
            (root / "sub" / "add.txt").write_text("created")

            inc = snapshot_incremental(
                root, before, ["mod.txt", str(root / "del.txt"), "sub/add.txt"], cache
            )
            full = snapshot(root)
            self.assertEqual(inc["files"], full["files"])
            self.assertEqual(diff(before, inc), diff(before, full))
            self.assertEqual(diff(before, inc)["counts"], {"added": 1, "modified": 1, "deleted": 1})

    def test_falls_back_on_traversal_incomplete_or_symlink_parent(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            (root / "a.txt").write_text("one")
            before = snapshot(root)
            (root / "b.txt").write_text("two")

            # Traversal falls back to full snapshot and still picks up b.txt
            res = snapshot_incremental(root, before, ["../escape.txt"])
            self.assertEqual(res["files"], snapshot(root)["files"])

            # Incomplete before falls back to full snapshot
            incomplete = {**before, "complete": False}
            res2 = snapshot_incremental(root, incomplete, ["a.txt"])
            self.assertEqual(res2["files"], snapshot(root)["files"])

            # Symlink parent falls back safely
            (Path(outside) / "secret.txt").write_text("secret")
            (root / "linkdir").symlink_to(outside)
            res3 = snapshot_incremental(root, before, ["linkdir/secret.txt"])
            self.assertEqual(res3["files"], snapshot(root)["files"])

    def test_respects_max_files_limit_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.txt").write_text("one")
            before = snapshot(root)
            (root / "b.txt").write_text("two")
            with patch("chagent.workspace_manifest.MAX_FILES", 1):
                res = snapshot_incremental(root, before, ["b.txt"])
            self.assertFalse(res["complete"])

    def test_file_modified_during_hash_does_not_pollute_manifest_cache(self):
        """P1-3: File changing between lstat and post-hash lstat must never poison ManifestCache."""
        from chagent import workspace_manifest as wm

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "race.txt"
            target.write_text("v1")
            cache = ManifestCache()
            before = snapshot(root, cache)
            target.write_text("v2-hashed")

            real_hash_one = wm._hash_one
            mutated = False

            def racing_hash_one(path: Path):
                nonlocal mutated
                digest, problem = real_hash_one(path)
                if not mutated and path.name == "race.txt":
                    mutated = True
                    # Mutate file AFTER hashing (simulating concurrent write before post-hash lstat)
                    target.write_text("v3-after-hash-longer")
                return digest, problem

            with patch("chagent.workspace_manifest._hash_one", side_effect=racing_hash_one):
                inc = snapshot_incremental(root, before, ["race.txt"], cache)

            fresh_full = snapshot(root)
            cached_full = snapshot(root, cache)
            self.assertEqual(inc["files"], fresh_full["files"])
            self.assertEqual(cached_full["files"], fresh_full["files"], "ManifestCache must not be polluted by stale digest")


class RunnerIncrementalManifestTests(unittest.IsolatedAsyncioTestCase):
    def _make_runner(self, workspace: Path, client, *, extra_tools=()):
        now = datetime.now(timezone.utc)
        session = Session(id=uuid4(), workspace_id=uuid4(), workspace=workspace, title="t", created_at=now, updated_at=now)
        conversations = _FakeConversations(session)
        runs = _FakeRuns(conversations)
        registry = ToolRegistry()
        registry.register(ReadFileTool())
        registry.register(WriteFileTool())
        registry.register(EditFileTool())
        registry.register(ApplyPatchTool())
        for tool in extra_tools:
            registry.register(tool)
        executor = ToolExecutor(registry, allow_host_commands=True)
        model = Model(id="test", api="fake", provider="fake", context_window=100_000, max_tokens=4096)
        runner = AgentRunner(model, client, BasicContextBuilder(), executor, conversations, runs, max_tool_concurrency=2)
        runner.scheduler = ToolScheduler(runs, max_concurrency=2, gates=())
        return runner, session, runs

    async def test_readonly_run_skips_after_full_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "hello.txt").write_text("world")
            client = _ScriptedClient([
                [ToolCall("c1", "read_file", {"path": "hello.txt"})],
                [TextContent("done")],
            ])
            runner, session, runs = self._make_runner(root, client)

            snap_calls = 0
            real_snapshot = snapshot

            def counted_snapshot(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                return real_snapshot(*args, **kwargs)

            with patch("chagent.agent.runner.snapshot", side_effect=counted_snapshot):
                await runner.run(session.id, "read hello.txt")

            self.assertEqual(snap_calls, 1, "Read-only run must skip second full-tree snapshot")
            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            self.assertEqual(len(after_events), 1)
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 0, "modified": 0, "deleted": 0})

    async def test_file_write_run_uses_incremental_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "existing.txt").write_text("keep")
            client = _ScriptedClient([
                [ToolCall("c1", "write_file", {"path": "new.txt", "content": "hello"})],
                [TextContent("written")],
            ])
            runner, session, runs = self._make_runner(root, client)

            snap_calls = 0
            inc_calls = 0
            real_snapshot = snapshot
            real_inc = snapshot_incremental

            def counted_snapshot(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                return real_snapshot(*args, **kwargs)

            def counted_inc(*args, **kwargs):
                nonlocal inc_calls
                inc_calls += 1
                return real_inc(*args, **kwargs)

            with (
                patch("chagent.agent.runner.snapshot", side_effect=counted_snapshot),
                patch("chagent.agent.runner.snapshot_incremental", side_effect=counted_inc),
            ):
                await runner.run(session.id, "write new.txt")

            self.assertEqual(snap_calls, 1)
            self.assertEqual(inc_calls, 1)
            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 1, "modified": 0, "deleted": 0})
            self.assertEqual([item["path"] for item in after_events[0]["diff"]["added"]], ["new.txt"])

    async def test_command_run_forces_full_after_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = _ScriptedClient([
                [ToolCall("c1", "dummy_cmd", {"filename": "side_effect.txt"})],
                [TextContent("done")],
            ])
            runner, session, runs = self._make_runner(root, client, extra_tools=[_DummyCommandTool()])

            snap_calls = 0
            real_snapshot = snapshot

            def counted_snapshot(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                return real_snapshot(*args, **kwargs)

            with patch("chagent.agent.runner.snapshot", side_effect=counted_snapshot):
                await runner.run(session.id, "run dummy command")

            self.assertEqual(snap_calls, 2, "Host command run must perform full after-snapshot")
            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 1, "modified": 0, "deleted": 0})
            self.assertEqual([item["path"] for item in after_events[0]["diff"]["added"]], ["side_effect.txt"])

    async def test_env_flag_disables_incremental_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.txt").write_text("1")
            client = _ScriptedClient([[TextContent("plain answer")]])
            runner, session, _ = self._make_runner(root, client)

            snap_calls = 0
            real_snapshot = snapshot

            def counted_snapshot(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                return real_snapshot(*args, **kwargs)

            with (
                patch.dict(os.environ, {"CHAGENT_INCREMENTAL_MANIFEST": "false"}),
                patch("chagent.agent.runner.snapshot", side_effect=counted_snapshot),
            ):
                await runner.run(session.id, "hi")

            self.assertEqual(snap_calls, 2)

    async def test_apply_patch_delete_falls_back_to_full_snapshot_capturing_trash(self):
        """P1-2: Real ApplyPatchTool deletion creates .chagent/trash/<uuid>/* and must match full snapshot 100%."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.txt").write_text("remove me\n")
            (root / "keep.txt").write_text("stay\n")
            before_ref = snapshot(root)
            delete_patch = "--- a/a.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-remove me\n"
            client = _ScriptedClient([
                [ToolCall("c1", "apply_patch", {"patch": delete_patch})],
                [TextContent("deleted")],
            ])
            runner, session, runs = self._make_runner(root, client)
            await runner.run(session.id, "delete a.txt via apply_patch")

            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            self.assertEqual(len(after_events), 1)
            full_after = snapshot(root)
            expected_diff = diff(before_ref, full_after)
            self.assertEqual(after_events[0]["diff"], expected_diff)
            # Trash metadata.json + payload must be captured (added=2, deleted=1).
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 2, "modified": 0, "deleted": 1})
            # Subsequent cached snapshot matches uncached full snapshot.
            cache = runner._manifest_cache(root)
            self.assertEqual(snapshot(root, cache)["files"], full_after["files"])

    async def test_apply_patch_mixed_create_modify_delete_and_partial_failure_parity(self):
        """P1-2: Mixed create/modify/delete and partial-commit failure both match full snapshot 100%."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mod.txt").write_text("old\n")
            (root / "del.txt").write_text("bye\n")
            before_ref = snapshot(root)
            mixed_patch = (
                "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n"
                "--- a/mod.txt\n+++ b/mod.txt\n@@ -1 +1 @@\n-old\n+new\n"
                "--- a/del.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
            )
            client = _ScriptedClient([
                [ToolCall("c1", "apply_patch", {"patch": mixed_patch})],
                [TextContent("mixed done")],
            ])
            runner, session, runs = self._make_runner(root, client)
            await runner.run(session.id, "mixed patch")

            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            full_after = snapshot(root)
            self.assertEqual(after_events[0]["diff"], diff(before_ref, full_after))
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 3, "modified": 1, "deleted": 1})

        # Partial failure: first file commits, second file fails -> full scan captures file 1.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first.txt").write_text("v1\n")
            (root / "second.txt").write_text("v1\n")
            before_ref = snapshot(root)
            patch_two = (
                "--- a/first.txt\n+++ b/first.txt\n@@ -1 +1 @@\n-v1\n+v2\n"
                "--- a/second.txt\n+++ b/second.txt\n@@ -1 +1 @@\n-v1\n+v2\n"
            )
            from chagent.files import FileService
            real_write = FileService.write

            def fail_second(self_fs, path, data, **kw):
                if "second.txt" in path:
                    raise OSError("simulated disk error on second file")
                return real_write(self_fs, path, data, **kw)

            client = _ScriptedClient([
                [ToolCall("c1", "apply_patch", {"patch": patch_two})],
                [TextContent("partial failure handled")],
            ])
            runner, session, runs = self._make_runner(root, client)
            with patch.object(FileService, "write", fail_second):
                await runner.run(session.id, "partial patch failure")

            after_events = [payload for kind, payload in runs.events if kind == "workspace_manifest_after"]
            full_after = snapshot(root)
            self.assertEqual(after_events[0]["diff"], diff(before_ref, full_after))
            self.assertEqual(after_events[0]["diff"]["counts"], {"added": 0, "modified": 1, "deleted": 0})


if __name__ == "__main__":
    unittest.main()
