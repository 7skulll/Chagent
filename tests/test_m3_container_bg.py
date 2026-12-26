"""M3-4 tests: container daemon temporary background processes and run-end cleanup."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from chagent.config import Settings
from chagent.hostexec.daemon_client import ContainerDaemonClient, DaemonUnavailableError, command_daemon_source
from chagent.tools.command import ExecCommandTool
from chagent.tools.context import ToolContext
from chagent.tools.processes import ProcessTool
from chagent.tools.sandbox import Sandbox, SandboxSettings


@unittest.skipUnless(os.name == "posix", "POSIX command daemon")
class ContainerDaemonBgTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.client = ContainerDaemonClient([sys.executable, "-I", "-c", command_daemon_source()])

    async def asyncTearDown(self):
        await self.client.close()

    def _env(self) -> dict[str, str]:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root), "TMPDIR": str(self.root)}

    async def test_start_read_stop_bg_and_zero_orphan(self):
        run_id = str(uuid4())
        pid = await self.client.start_bg(
            process_id="bg-1",
            run_id=run_id,
            argv=[
                sys.executable, "-c",
                "import time; from pathlib import Path; "
                "print('line-1', flush=True); time.sleep(0.05); "
                "print('line-2', flush=True); time.sleep(0.6); "
                "Path('bg-orphan').write_text('bad')",
            ],
            cwd=str(self.root),
            env=self._env(),
            timeout_seconds=10.0,
        )
        self.assertGreater(pid, 0)

        r1 = await self.client.read_bg(process_id="bg-1", run_id=run_id, since=0, wait_ms=2000)
        self.assertTrue(r1.running)
        self.assertIn("line-1", r1.output)

        # Wait for second line using cursor.
        collected = r1.output
        cursor = r1.next_cursor
        if "line-2" not in collected:
            r2 = await self.client.read_bg(process_id="bg-1", run_id=run_id, since=cursor, wait_ms=2000)
            collected += r2.output
        self.assertIn("line-2", collected)

        # Other run cannot read or stop this process.
        other_run = str(uuid4())
        with self.assertRaises(RuntimeError):
            await self.client.read_bg(process_id="bg-1", run_id=other_run)
        with self.assertRaises(RuntimeError):
            await self.client.stop_bg(process_id="bg-1", run_id=other_run)

        stopped = await self.client.stop_bg(process_id="bg-1", run_id=run_id)
        self.assertTrue(stopped.cleanup_confirmed)
        await asyncio.sleep(0.7)
        self.assertFalse((self.root / "bg-orphan").exists(), "Stopped background process must not leave survivors")

    async def test_stop_run_bg_isolates_runs(self):
        run_a, run_b = str(uuid4()), str(uuid4())
        await self.client.start_bg(
            process_id="bg-a", run_id=run_a,
            argv=[sys.executable, "-c", "import time; print('a', flush=True); time.sleep(30)"],
            cwd=str(self.root), env=self._env(), timeout_seconds=30.0,
        )
        await self.client.start_bg(
            process_id="bg-b", run_id=run_b,
            argv=[sys.executable, "-c", "import time; print('b', flush=True); time.sleep(30)"],
            cwd=str(self.root), env=self._env(), timeout_seconds=30.0,
        )
        count, ok = await self.client.stop_run_bg(run_id=run_a)
        self.assertEqual(count, 1)
        self.assertTrue(ok)
        # Run A's process is gone, Run B's process is still alive.
        with self.assertRaises(RuntimeError):
            await self.client.read_bg(process_id="bg-a", run_id=run_a)
        rb = await self.client.read_bg(process_id="bg-b", run_id=run_b, since=0, wait_ms=1000)
        self.assertTrue(rb.running)
        self.assertIn("b", rb.output)

    async def test_bg_wall_clock_timeout(self):
        run_id = str(uuid4())
        await self.client.start_bg(
            process_id="bg-timeout", run_id=run_id,
            argv=[sys.executable, "-c", "import time; print('start', flush=True); time.sleep(10)"],
            cwd=str(self.root), env=self._env(), timeout_seconds=0.1,
        )
        await asyncio.sleep(0.25)
        res = await self.client.read_bg(process_id="bg-timeout", run_id=run_id, since=0)
        self.assertFalse(res.running)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.exit_code, 124)

    async def test_exec_command_process_tool_and_sandbox_release_cleanup(self):
        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client

        run_id = uuid4()
        ctx = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_id)
        exec_tool = ExecCommandTool(sandbox, None, process_stdin=False)
        proc_tool = ProcessTool(None, sandbox=sandbox, allowed_actions=("list", "read", "stop"))

        with (
            patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)),
            patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))),
        ):
            res = await exec_tool.execute(
                "c1",
                {
                    "cmd": (
                        f"{sys.executable} -c \""
                        "import time; from pathlib import Path; "
                        "print('server-ready', flush=True); time.sleep(0.5); "
                        "Path('release-orphan').write_text('bad')\""
                    ),
                    "yield_time_ms": 200,
                },
                context=ctx,
            )
            self.assertFalse(res.is_error, res.content)
            self.assertTrue(res.details["running"])
            pid = res.details["process_id"]
            self.assertIn("server-ready", res.details["output"])

            listed = await proc_tool.execute("c2", {"action": "list"}, context=ctx)
            self.assertEqual(len(listed.details["processes"]), 1)
            self.assertEqual(listed.details["processes"][0]["process_id"], pid)

            read = await proc_tool.execute(
                "c3", {"action": "read", "process_id": pid, "since": 0, "wait_ms": 100}, context=ctx
            )
            self.assertIn("server-ready", read.details["output"])

            # Release run: must kill background process and confirm cleanup.
            await sandbox.release(run_id)

        self.assertEqual(sandbox.list_bg_for_run(run_id), [])
        await asyncio.sleep(0.6)
        self.assertFalse((self.root / "release-orphan").exists(), "Sandbox.release must leave zero residual processes")

    async def test_env_flag_disables_container_bg_processes(self):
        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        ctx = ToolContext(workspace=self.root, session_id=uuid4(), run_id=uuid4())
        exec_tool = ExecCommandTool(sandbox, None, process_stdin=False)
        with patch.dict(os.environ, {"CHAGENT_CONTAINER_BG_PROCESSES": "false"}):
            with self.assertRaises(ValueError):
                await exec_tool.execute("c1", {"cmd": "sleep 1", "yield_time_ms": 100}, context=ctx)

    async def test_cancel_during_start_bg_still_cleans_remote_process_on_release(self):
        """P1-2: Cancellation between remote spawn and RPC return must still clean up on release()."""
        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run_id = uuid4()

        real_start_bg = self.client.start_bg
        spawned = asyncio.Event()

        async def slow_reply_start_bg(**kwargs):
            pid = await real_start_bg(**kwargs)
            spawned.set()
            # Simulate cancellation arriving before start_bg returns to caller.
            await asyncio.sleep(10)
            return pid

        with (
            patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)),
            patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))),
            patch.object(self.client, "start_bg", side_effect=slow_reply_start_bg),
        ):
            task = asyncio.create_task(
                sandbox.start_bg_in_daemon(
                    [
                        sys.executable, "-c",
                        "import time; from pathlib import Path; time.sleep(0.4); "
                        "Path('cancel-window-orphan').write_text('bad')",
                    ],
                    self.root, owner=run_id, command="orphan-test",
                )
            )
            await asyncio.wait_for(spawned.wait(), 3.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # release() MUST still stop the process even though start_bg never returned!
            await sandbox.release(run_id)
            # Second stop_run_bg is idempotent.
            stopped2, ok2 = await sandbox.stop_run_bg(run_id)
            self.assertEqual((stopped2, ok2), (0, True))

        await asyncio.sleep(0.5)
        self.assertFalse((self.root / "cancel-window-orphan").exists())

    async def test_dead_daemon_marks_cleanup_pending_and_never_fakes_confirmed(self):
        """P1-2: Dead daemon after starting bg process must return cleanup_confirmed=False and mark cleanup_pending."""
        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run_id = uuid4()

        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)):
            await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                self.root, owner=run_id, command="sleep",
            )
        # Simulate daemon crash / disconnect
        await self.client.close()
        stopped, ok = await sandbox.stop_run_bg(run_id)
        self.assertFalse(ok, "Dead daemon must never report cleanup_confirmed=True")
        self.assertIn(name, sandbox._cleanup_pending)
        with self.assertRaises(RuntimeError):
            await sandbox.release(run_id)

    async def test_natural_exit_releases_quota_and_respects_settings(self):
        """P2-6: CHAGENT_MAX_PROCESSES/CHAGENT_PROCESS_TIMEOUT apply and natural exits free quota."""
        settings = Settings(
            execution_profile="host-controller",
            max_processes=2,
            process_timeout=15.0,
        )
        sandbox = Sandbox.from_settings(settings)
        self.assertEqual(sandbox.bg_max_per_run, 2)
        self.assertEqual(sandbox.bg_wall_timeout, 15.0)

        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run_id = uuid4()
        ctx = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_id)
        proc_tool = ProcessTool(None, sandbox=sandbox, allowed_actions=("list", "read", "stop"))

        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)):
            # Fill quota=2 with one long-lived and one quick-exiting process.
            p_long, _ = await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                self.root, owner=run_id, command="long",
            )
            p_short, _ = await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "print('done', flush=True)"],
                self.root, owner=run_id, command="short",
            )
            # Wait for short process to exit naturally WITHOUT calling read().
            await asyncio.sleep(0.25)

            # list() must reflect real live status (short exited, long running).
            listed = await proc_tool.execute("l1", {"action": "list"}, context=ctx)
            by_id = {p["process_id"]: p for p in listed.details["processes"]}
            self.assertTrue(by_id[p_long]["running"])
            self.assertFalse(by_id[p_short]["running"])
            self.assertEqual(by_id[p_short]["exit_code"], 0)

            # Starting a 3rd process must succeed because short released its quota slot.
            p_third, _ = await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                self.root, owner=run_id, command="third",
            )
            # Now 2 live processes (p_long + p_third): starting a 4th must hit quota=2.
            with self.assertRaises(RuntimeError):
                await sandbox.start_bg_in_daemon(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    self.root, owner=run_id, command="fourth",
                )
            self.assertTrue(p_third.startswith("bg-"))
            await sandbox.stop_run_bg(run_id)

    async def test_daemon_restart_with_surviving_bg_child_marks_cleanup_pending_and_blocks_reuse(self):
        """P1-1: Killing daemon while bg child survives and restarting daemon must NEVER confirm cleanup."""
        import signal as signals

        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run_id = uuid4()
        pid_file = self.root / "child.pid"

        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)):
            await sandbox.start_bg_in_daemon(
                [
                    sys.executable, "-c",
                    f"import os, time; from pathlib import Path; "
                    f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)",
                ],
                self.root, owner=run_id, command="surviving-child",
            )
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                await asyncio.sleep(0.02)
            child_pid = int(pid_file.read_text().strip())

            def _reap_test_child():
                try:
                    os.kill(child_pid, signals.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_reap_test_child)

            # Force-kill the old daemon process (SIGKILL) while child keeps running.
            self.client._process.kill()
            await self.client._process.wait()
            await asyncio.sleep(0.05)

            # Restart daemon via ensure_started() — new daemon has empty memory table!
            await self.client.ensure_started()
            self.assertTrue(self.client.alive)
            # Confirm old child is genuinely still alive.
            os.kill(child_pid, 0)

            # stop_run_bg MUST detect daemon generation mismatch and refuse false confirmation.
            stopped, ok = await sandbox.stop_run_bg(run_id)
            self.assertFalse(ok, "Restarted daemon must never confirm cleanup of old daemon's bg process")
            self.assertIn(name, sandbox._cleanup_pending)
            # Repeated stop_run_bg stays False (idempotent, never flips to True).
            _, ok_repeat = await sandbox.stop_run_bg(run_id)
            self.assertFalse(ok_repeat)

        # Container reuse is blocked by in-memory cleanup_pending.
        with self.assertRaises(RuntimeError):
            await sandbox.ensure_container(self.root)

    async def test_daemon_restart_then_ordinary_command_still_fails_release(self):
        """P1-1: Running a normal command on a restarted daemon must not clear old bg cleanup_pending."""
        import signal as signals

        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run_id = uuid4()
        pid_file = self.root / "child2.pid"

        with (
            patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)),
            patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))),
        ):
            await sandbox.start_bg_in_daemon(
                [
                    sys.executable, "-c",
                    f"import os, time; from pathlib import Path; "
                    f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)",
                ],
                self.root, owner=run_id, command="surviving-child-2",
            )
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                await asyncio.sleep(0.02)
            child_pid = int(pid_file.read_text().strip())

            def _reap():
                try:
                    os.kill(child_pid, signals.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_reap)

            self.client._process.kill()
            await self.client._process.wait()
            await asyncio.sleep(0.05)

            # Ordinary command triggers ensure_started() on a new daemon instance.
            res = await self.client.run(
                invocation="norm-1", argv=["/bin/sh", "-c", "printf ok"],
                cwd=str(self.root), env=self._env(), control=str(self.root / "ctrl-norm"),
                timeout_seconds=5.0, on_chunk=lambda _: None,
            )
            self.assertEqual(res.exit_code, 0)

            with self.assertRaises(RuntimeError):
                await sandbox.release(run_id)
            self.assertIn(name, sandbox._cleanup_pending)

    async def test_runner_fails_run_and_marks_audit_incomplete_when_bg_cleanup_unconfirmed(self):
        """P1-1: AgentRunner must not mark run completed or emit complete manifest when stop_run_bg fails."""
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from chagent.agent.runner import AgentRunner, RunFailedError
        from chagent.context.builder import BasicContextBuilder
        from chagent.domain.messages import AssistantMessage, TextContent
        from chagent.domain.runs import StoredMessage
        from chagent.domain.sessions import Session
        from chagent.models.base import Model
        from chagent.models.events import DoneEvent, StartEvent
        from chagent.tools.executor import ToolExecutor
        from chagent.tools.registry import ToolRegistry
        from chagent.tools.scheduler import ToolScheduler

        now = datetime.now(timezone.utc)
        session = Session(id=uuid4(), workspace_id=uuid4(), workspace=self.root, title="t", created_at=now, updated_at=now)
        msgs: list[StoredMessage] = []
        events: list[tuple[str, dict]] = []
        statuses: dict = {}

        class _Convs:
            async def get_session(self, sid): return session
            async def messages(self, sid, **kw): return list(msgs)
            async def task_state(self, sid): return None

        class _Runs:
            database = SimpleNamespace(run_owners={})
            async def reap_expired(self, **kw): return []
            async def begin(self, sid, msg, **kw):
                rid = uuid4(); statuses[rid] = "running"
                msgs.append(StoredMessage(uuid4(), len(msgs) + 1, msg, rid))
                return rid
            async def get(self, rid): return {"id": rid, "status": statuses.get(rid)}
            async def event(self, rid, kind, payload): events.append((kind, payload))
            async def emit(self, rid, kind, payload): events.append((kind, payload))
            async def flush_events(self, rid): pass
            async def close_events(self, rid): pass
            def event_failure(self, rid): return asyncio.get_running_loop().create_future()
            async def heartbeat(self, rid, lease_seconds=30): pass
            async def recovery_facts(self, sid, **kw): return []
            async def start_model_call(self, rid, it, built): return uuid4()
            async def save_response(self, rid, sid, mcid, msg):
                rec = StoredMessage(uuid4(), len(msgs) + 1, msg, rid)
                msgs.append(rec)
                return rec
            async def finish(self, rid, status, error=None, **kw):
                statuses[rid] = status
                events.append((f"run_{status}", {"error": error}))

        class _Client:
            async def stream(self, req):
                yield StartEvent(AssistantMessage([], "fake", "test", "test", 0, "pending"))
                yield DoneEvent("stop", AssistantMessage([TextContent("done")], "fake", "test", "test", 0, "stop"))

        class _FailingBgSandbox:
            settings = SandboxSettings(containerized=False, host_controller=False)
            async def audit(self, workspace, *, owner=None): return {"boundary": "none", "available": True}
            async def stop_run_bg(self, rid): return 0, False
            async def release(self, rid): raise RuntimeError("cleanup_pending")

        runs = _Runs()
        model = Model(id="test", api="fake", provider="fake", context_window=100_000, max_tokens=4096)
        runner = AgentRunner(model, _Client(), BasicContextBuilder(), ToolExecutor(ToolRegistry()), _Convs(), runs)
        runner.scheduler = ToolScheduler(runs, max_concurrency=2, gates=())
        runner.sandbox = _FailingBgSandbox()

        with self.assertRaises(RunFailedError) as raised:
            await runner.run(session.id, "finish with unconfirmed bg cleanup")

        self.assertIn("cleanup could not be confirmed", str(raised.exception))
        kinds = [k for k, _ in events]
        self.assertIn("container_bg_cleanup_failed", kinds)
        self.assertIn("workspace_manifest_unavailable", kinds)
        self.assertNotIn("workspace_manifest_after", kinds)
        self.assertIn("run_failed", kinds)
        self.assertNotIn("run_completed", kinds)

    async def test_release_after_cleanup_failure_frees_lease_and_allows_rebuild_without_tainting_new_container(self):
        """P1 recovery: failed cleanup releases terminated run's lease, allows rebuild, and ignores stale callbacks."""
        import json as _json
        from hashlib import sha256

        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid-1", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client
        run1 = uuid4()

        expected_hash = sha256(os.fsencode(self.root)).hexdigest()
        inspect_payload = _json.dumps({
            "Image": "img",
            "State": {"Running": True},
            "Config": {"Labels": {"chagent.workspace": expected_hash}},
            "Mounts": [{"Type": "bind", "Source": str(self.root), "Destination": str(self.root)}],
        })

        class _FakeConn:
            def __init__(self, active_run=False, active_site=False):
                self.active_run = active_run
                self.active_site = active_site
                self.queries = []

            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            async def execute(self, sql_text, params=()):
                self.queries.append((sql_text, params))
                class _Cur:
                    def __init__(self, row): self._row = row
                    async def fetchone(self): return self._row
                    async def fetchall(self): return []
                if "active_run" in sql_text:
                    return _Cur({"active_run": self.active_run, "active_site": self.active_site})
                return _Cur(None)

        class _FakeDB:
            def __init__(self):
                self.conn = _FakeConn()
            def connection(self):
                return self.conn

        db = _FakeDB()
        removed = []

        async def fake_docker(*args, **kwargs):
            if args[:2] == ("image", "inspect"):
                return 0, "img\n"
            if args[:1] == ("inspect",):
                return 0, inspect_payload
            if args[:2] == ("rm", "-f"):
                removed.append(args[2])
                return 0, ""
            return 1, ""

        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)), \
             patch.object(sandbox, "_docker", side_effect=fake_docker), \
             patch.object(sandbox, "_site_worker_running", AsyncMock(return_value=False)):
            await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                self.root, owner=run1, command="bg",
            )
            self.assertIn(str(run1), sandbox._run_containers)
            # Kill daemon so cleanup cannot be confirmed.
            await self.client.close()

            # 1st release raises cleanup_pending AND frees run1's active lease.
            with self.assertRaises(RuntimeError):
                await sandbox.release(run1)
            self.assertNotIn(str(run1), sandbox._run_containers)
            self.assertIn(name, sandbox._cleanup_pending)

            # Repeated release before rebuild stays idempotent (still raises).
            with self.assertRaises(RuntimeError):
                await sandbox.release(run1)

            # Active other run on same container MUST still block rebuild.
            run_other = uuid4()
            sandbox._run_containers[str(run_other)] = name
            with self.assertRaises(RuntimeError):
                await sandbox.rebuild_container(self.root, uuid4(), db)
            sandbox._run_containers.pop(str(run_other), None)

            # Active site MUST still block rebuild.
            db.conn.active_site = True
            with self.assertRaises(RuntimeError):
                await sandbox.rebuild_container(self.root, uuid4(), db)
            db.conn.active_site = False

            # Failed container removal MUST keep cleanup_pending intact.
            with patch.object(sandbox, "_remove_container", AsyncMock(side_effect=RuntimeError("rm failed"))):
                with self.assertRaises(RuntimeError):
                    await sandbox.rebuild_container(self.root, uuid4(), db)
            self.assertIn(name, sandbox._cleanup_pending)

            # Real rebuild succeeds once no active run/site exists.
            rebuilt = await sandbox.rebuild_container(self.root, uuid4(), db)
            self.assertEqual(rebuilt, name)
            self.assertEqual(removed, [name])
            self.assertNotIn(name, sandbox._cleanup_pending)

            # Delayed stale callback from old run1 MUST NOT re-taint new container!
            sandbox._bg_attempted[str(run1)] = (name, 0, {"old-daemon"})
            stopped, ok = await sandbox.stop_run_bg(run1)
            self.assertEqual((stopped, ok), (0, True))
            self.assertNotIn(name, sandbox._cleanup_pending)


@unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
class PostgresContainerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """P1 PostgreSQL integration: cleanup_pending persistence, restart isolation, rebuild & idle reap."""

    async def asyncSetUp(self):
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate
        from chagent.storage.repositories import ConversationRepository

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.schema = "chagent_m3_pg_rec_" + uuid4().hex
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
        self.session_id = await self.conversations.create_session(self.root)
        session = await self.conversations.get_session(self.session_id)
        self.workspace_id = session.workspace_id
        self.client = ContainerDaemonClient([sys.executable, "-I", "-c", command_daemon_source()])
        self.addAsyncCleanup(self.client.close)

    async def test_cleanup_pending_persists_across_restart_and_recovers_via_rebuild_and_idle_reap(self):
        import json as _json
        from hashlib import sha256

        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        sandbox.database = self.database
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        sandbox._daemons[name] = self.client

        # Seed active workspace_bindings + workspace_containers rows as production host-controller does.
        st = self.root.stat()
        async with self.database.connection() as conn:
            await conn.execute(
                "INSERT INTO workspace_bindings (workspace_id, host_path, device, inode, state) "
                "VALUES (%s, %s, %s, %s, 'active') ON CONFLICT DO NOTHING",
                (self.workspace_id, str(self.root), st.st_dev, st.st_ino),
            )
        await sandbox._touch_container(self.root, name, "img", stale=False)

        run_id = uuid4()
        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)):
            await sandbox.start_bg_in_daemon(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                self.root, owner=run_id, command="sleep",
            )
        await self.client.close()
        with self.assertRaises(RuntimeError):
            await sandbox.release(run_id)
        self.assertNotIn(str(run_id), sandbox._run_containers)

        # Verify DB persisted cleanup_pending=true.
        async with self.database.connection() as conn:
            cur = await conn.execute(
                "SELECT cleanup_pending FROM workspace_containers WHERE workspace_id=%s", (self.workspace_id,))
            self.assertTrue((await cur.fetchone())["cleanup_pending"])

        # Simulate controller restart (fresh Sandbox with empty in-memory state):
        # MUST still block ensure_container() via DB cleanup_pending=true!
        restarted = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        restarted.database = self.database
        with self.assertRaises(RuntimeError) as raised:
            await restarted.ensure_container(self.root)
        self.assertIn("cleanup_pending", str(raised.exception))

        # Backdate last_used_at and verify reap_idle_containers reaps the cleanup_pending container!
        async with self.database.connection() as conn:
            await conn.execute(
                "UPDATE workspace_containers SET last_used_at = now() - interval '2 hours' WHERE workspace_id=%s",
                (self.workspace_id,),
            )
        expected_hash = sha256(os.fsencode(self.root)).hexdigest()
        inspect_payload = _json.dumps({
            "Image": "img",
            "State": {"Running": True},
            "Config": {"Labels": {"chagent.workspace": expected_hash}},
            "Mounts": [{"Type": "bind", "Source": str(self.root), "Destination": str(self.root)}],
        })

        async def fake_docker(*args, **kwargs):
            if args[:1] == ("inspect",):
                return 0, inspect_payload
            if args[:2] == ("rm", "-f"):
                return 0, ""
            return 1, ""

        with patch.object(restarted, "_docker", side_effect=fake_docker), \
             patch.object(restarted, "_site_worker_running", AsyncMock(return_value=False)):
            reaped = await restarted.reap_idle_containers(self.database, idle_seconds=60)
        self.assertEqual(reaped, 1)

        async with self.database.connection() as conn:
            cur = await conn.execute(
                "SELECT state, cleanup_pending FROM workspace_containers WHERE workspace_id=%s",
                (self.workspace_id,),
            )
            row = await cur.fetchone()
        self.assertEqual(row["state"], "reaped")
        self.assertFalse(row["cleanup_pending"])


if __name__ == "__main__":
    unittest.main()
