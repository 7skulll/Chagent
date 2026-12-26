"""M3-4 L3 real Docker container integration tests for background processes and recovery.

Requires a running Docker daemon, the configured executor image (default ``chagent:local``),
and ``CHAGENT_TEST_DOCKER=1``. Uses an isolated temporary workspace and removes only the
container created by each test.
"""

import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from chagent.config import Settings
from chagent.tools.command import ExecCommandTool
from chagent.tools.context import ToolContext
from chagent.tools.processes import ProcessTool
from chagent.tools.sandbox import Sandbox, SandboxSettings


@unittest.skipUnless(os.environ.get("CHAGENT_TEST_DOCKER") == "1", "Set CHAGENT_TEST_DOCKER=1")
class RealDockerBgProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="chagent-m3-docker-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.sandbox = Sandbox(SandboxSettings(
            containerized=True, host_controller=True, max_processes=4, process_timeout=60.0,
        ))
        self.container_name = self.sandbox.container_name(self.root)
        self.exec_tool = ExecCommandTool(self.sandbox, None, process_stdin=False)
        self.proc_tool = ProcessTool(None, sandbox=self.sandbox, allowed_actions=("list", "read", "stop"))

        async def _cleanup_container():
            await self.sandbox._close_daemon(self.container_name)
            try:
                await self.sandbox._docker("rm", "-f", self.container_name)
            except Exception:
                pass

        self.addAsyncCleanup(_cleanup_container)

    async def _container_ps(self) -> str:
        code, out = await self.sandbox._docker(
            "exec", self.container_name, "/app/.venv/bin/python", "-c",
            "from pathlib import Path\n"
            "for p in Path('/proc').iterdir():\n"
            "    if p.name.isdigit():\n"
            "        try:\n"
            "            cmd = (p / 'cmdline').read_bytes().replace(b'\\x00', b' ').decode(errors='replace').strip()\n"
            "            if cmd: print(p.name, cmd)\n"
            "        except OSError: pass\n",
        )
        self.assertEqual(code, 0, out)
        return out

    async def _proc_identity(self, pid: int) -> tuple[str, str, int] | None:
        """Return (comm, starttime, sid) for ``pid`` inside the container, or None if absent."""
        code, out = await self.sandbox._docker(
            "exec", self.container_name, "/app/.venv/bin/python", "-c",
            f"from pathlib import Path; import json\n"
            f"p = Path('/proc/{int(pid)}')\n"
            f"if not p.exists(): print('ABSENT')\n"
            f"else:\n"
            f"    try:\n"
            f"        comm = (p / 'comm').read_text().strip()\n"
            f"        parts = (p / 'stat').read_text().rsplit(') ', 1)[1].split()\n"
            f"        print(json.dumps([comm, parts[19], int(parts[3])]))\n"
            f"    except OSError:\n"
            f"        print('ABSENT')\n",
        )
        self.assertEqual(code, 0, out)
        text = out.strip()
        if text == "ABSENT":
            return None
        import json
        comm, start, sid = json.loads(text)
        return comm, start, sid

    async def _container_id(self) -> str:
        code, out = await self.sandbox._docker("inspect", self.container_name, "--format", "{{.Id}}")
        self.assertEqual(code, 0, out)
        return out.strip()

    async def _assert_proc_gone(self, pid: int, expected_start: str | None = None) -> None:
        ident = await self._proc_identity(pid)
        if ident is not None and expected_start is not None:
            self.assertNotEqual(ident[1], expected_start, f"Process PID {pid} ({ident}) survived cleanup")
        else:
            self.assertIsNone(ident, f"Process PID {pid} ({ident}) survived cleanup")

    async def test_http_server_lifecycle_list_read_stop_and_release_zero_residue(self):
        run1 = uuid4()
        ctx1 = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run1)
        port = 18941
        # 1. Start temporary HTTP server via exec_command + yield_time_ms.
        server_script = self.root / "srv.py"
        server_script.write_text(
            "import http.server, socketserver, sys\n"
            "port = int(sys.argv[1])\n"
            "tag = sys.argv[2]\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "        self.wfile.write(b'm3-ok')\n"
            "    def log_message(self, *args):\n"
            "        pass\n"
            "socketserver.TCPServer.allow_reuse_address = True\n"
            "s = socketserver.TCPServer(('127.0.0.1', port), H)\n"
            "print(tag, flush=True)\n"
            "s.serve_forever()\n"
        )
        start_res = await self.exec_tool.execute(
            "s1",
            {
                "cmd": f"/app/.venv/bin/python -u {server_script} {port} HTTP_READY",
                "yield_time_ms": 500,
            },
            context=ctx1,
        )
        self.assertFalse(start_res.is_error, start_res.content)
        self.assertTrue(start_res.details["running"])
        pid1 = start_res.details["process_id"]

        # 2. Access the HTTP service from another ordinary command in the same container.
        probe_res = await self.exec_tool.execute(
            "p1",
            {
                "cmd": (
                    f"/app/.venv/bin/python -c \""
                    f"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:{port}').read().decode())\""
                ),
                "timeout_ms": 10_000,
            },
            context=ctx1,
        )
        self.assertFalse(probe_res.is_error, probe_res.content)
        self.assertIn("m3-ok", probe_res.details["output"])

        # 3. process(action="list") shows the live server.
        listed = await self.proc_tool.execute("l1", {"action": "list"}, context=ctx1)
        self.assertEqual(len(listed.details["processes"]), 1)
        self.assertEqual(listed.details["processes"][0]["process_id"], pid1)
        self.assertTrue(listed.details["processes"][0]["running"])

        # 4. process(action="read") reads output.
        read = await self.proc_tool.execute(
            "r1", {"action": "read", "process_id": pid1, "since": 0, "wait_ms": 500}, context=ctx1
        )
        self.assertIn("HTTP_READY", read.details["output"])

        # 5. process(action="stop") stops the server and closes the port.
        stopped = await self.proc_tool.execute("k1", {"action": "stop", "process_id": pid1}, context=ctx1)
        self.assertTrue(stopped.details["cleanup_confirmed"])
        closed_probe = await self.exec_tool.execute(
            "p2",
            {
                "cmd": (
                    f"/app/.venv/bin/python -c \""
                    f"import socket; s=socket.socket(); "
                    f"print('CLOSED' if s.connect_ex(('127.0.0.1', {port})) != 0 else 'OPEN')\""
                ),
                "timeout_ms": 10_000,
            },
            context=ctx1,
        )
        self.assertIn("CLOSED", closed_probe.details["output"])

        # 6. Start another server WITHOUT explicit stop, then release(run1) -> zero residue!
        port2 = 18942
        start2 = await self.exec_tool.execute(
            "s2",
            {
                "cmd": f"/app/.venv/bin/python -u {server_script} {port2} BG2_READY",
                "yield_time_ms": 400,
            },
            context=ctx1,
        )
        self.assertTrue(start2.details["running"])
        await self.sandbox.release(run1)
        self.assertNotIn(str(run1), self.sandbox._run_containers)

        ps_after = await self._container_ps()
        self.assertNotIn("BG2_READY", ps_after)
        self.assertNotIn(str(port2), ps_after)

    async def test_multi_run_isolation_and_timeout(self):
        run_a, run_b = uuid4(), uuid4()
        ctx_a = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_a)
        ctx_b = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_b)

        res_a = await self.exec_tool.execute(
            "a1", {"cmd": "/app/.venv/bin/python -u -c \"import time; print('A', flush=True); time.sleep(30)\"", "yield_time_ms": 200},
            context=ctx_a,
        )
        res_b = await self.exec_tool.execute(
            "b1", {"cmd": "/app/.venv/bin/python -u -c \"import time; print('B', flush=True); time.sleep(30)\"", "yield_time_ms": 200},
            context=ctx_b,
        )
        pid_a, pid_b = res_a.details["process_id"], res_b.details["process_id"]

        # Run B cannot read or stop Run A's process.
        with self.assertRaises(LookupError):
            await self.proc_tool.execute("x1", {"action": "read", "process_id": pid_a}, context=ctx_b)
        with self.assertRaises(LookupError):
            await self.proc_tool.execute("x2", {"action": "stop", "process_id": pid_a}, context=ctx_b)

        # Releasing Run A cleans up Run A without disturbing Run B.
        await self.sandbox.release(run_a)
        read_b = await self.proc_tool.execute("rb", {"action": "read", "process_id": pid_b, "since": 0}, context=ctx_b)
        self.assertTrue(read_b.details["running"])
        await self.sandbox.release(run_b)

        # Timeout test with short wall_timeout.
        self.sandbox.bg_wall_timeout = 0.25
        run_t = uuid4()
        ctx_t = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_t)
        res_t = await self.exec_tool.execute(
            "t1", {"cmd": "/app/.venv/bin/python -u -c \"import time; print('T', flush=True); time.sleep(10)\"", "yield_time_ms": 100},
            context=ctx_t,
        )
        await asyncio.sleep(0.45)
        rt = await self.proc_tool.execute("rt", {"action": "read", "process_id": res_t.details["process_id"], "since": 0}, context=ctx_t)
        self.assertFalse(rt.details["running"])
        self.assertTrue(rt.details["timed_out"])
        await self.sandbox.release(run_t)

    @unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
    async def test_daemon_crash_cleanup_pending_and_explicit_rebuild_in_real_docker(self):
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate
        from chagent.storage.repositories import ConversationRepository

        schema = "chagent_m3_docker_rec_" + uuid4().hex
        admin = await AsyncConnection.connect(os.environ["CHAGENT_TEST_DATABASE_URL"], autocommit=True)
        self.addAsyncCleanup(admin.close)
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        async def drop():
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addAsyncCleanup(drop)
        database = Database(Settings(database_url=make_conninfo(
            os.environ["CHAGENT_TEST_DATABASE_URL"], options=f"-c search_path={schema}")))
        self.addAsyncCleanup(database.close)
        await database.connect()
        await migrate(database)
        self.sandbox.database = database

        from chagent.domain.messages import UserMessage
        from chagent.storage.repositories import ConversationRepository, RunRepository

        convs = ConversationRepository(database)
        runs = RunRepository(database)
        sid = await convs.create_session(self.root)
        ws_id = (await convs.get_session(sid)).workspace_id

        run1 = await runs.begin(sid, UserMessage("run1", timestamp=1))
        ctx1 = ToolContext(workspace=self.root, session_id=sid, run_id=run1)
        start = await self.exec_tool.execute(
            "d1",
            {"cmd": "/app/.venv/bin/python -u -c \"import time; print('CRASH_TEST', flush=True); time.sleep(60)\"", "yield_time_ms": 200},
            context=ctx1,
        )
        self.assertTrue(start.details["running"])

        # Force-kill the host-side docker exec daemon client to simulate daemon crash.
        client = self.sandbox._daemons[self.container_name]
        client._process.kill()
        await client._process.wait()
        await asyncio.sleep(0.05)

        # Mark run1 terminal in DB, then release() enters cleanup_pending and frees run1's lease.
        await runs.finish(run1, "failed", "bg cleanup unconfirmed")
        with self.assertRaises(RuntimeError):
            await self.sandbox.release(run1)
        self.assertIn(self.container_name, self.sandbox._cleanup_pending)
        self.assertNotIn(str(run1), self.sandbox._run_containers)

        # Normal reuse is blocked.
        with self.assertRaises(RuntimeError):
            await self.sandbox.ensure_container(self.root)

        # Explicit rebuild replaces the container cleanly and clears cleanup_pending!
        rebuilt = await self.sandbox.rebuild_container(self.root, ws_id, database)
        self.assertEqual(rebuilt, self.container_name)
        self.assertNotIn(self.container_name, self.sandbox._cleanup_pending)

        # New run executes cleanly inside the rebuilt container!
        run2 = await runs.begin(sid, UserMessage("run2", timestamp=2))
        ctx2 = ToolContext(workspace=self.root, session_id=sid, run_id=run2)
        ok_res = await self.exec_tool.execute("d2", {"cmd": "printf REBUILT_OK", "timeout_ms": 10_000}, context=ctx2)
        self.assertFalse(ok_res.is_error, ok_res.content)
        self.assertIn("REBUILT_OK", ok_res.details["output"])
        await runs.finish(run2, "completed")
        await self.sandbox.release(run2)
        self.assertNotIn(str(run2), self.sandbox._run_containers)

    async def test_active_run_cancellation_cleans_up_container_bg_process(self):
        """Scenario 7: Cancelling a run while a container bg server is alive leaves zero residue."""
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from chagent.agent.runner import AgentRunner
        from chagent.context.builder import BasicContextBuilder
        from chagent.domain.messages import AssistantMessage, ToolCall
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
            async def event(self, rid, kind, payload): pass
            async def emit(self, rid, kind, payload): pass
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
            async def queue_tool_calls(self, rid, mcid, calls): return [uuid4() for _ in calls]
            async def call_attempts(self, ids): return {i: 1 for i in ids}
            async def start_tool_call(self, rid, mcid, call, *, record_id): return record_id
            async def save_tool_result(self, rid, sid, record_id, result, msg):
                rec = StoredMessage(uuid4(), len(msgs) + 1, msg, rid)
                msgs.append(rec)
                return rec
            async def finish(self, rid, status, error=None, **kw): statuses[rid] = status

        bg_started = asyncio.Event()

        class _Client:
            def __init__(self):
                self.turn = 0

            async def stream(self, req):
                self.turn += 1
                yield StartEvent(AssistantMessage([], "fake", "test", "test", 0, "pending"))
                if self.turn == 1:
                    call = ToolCall(
                        "c1", "exec_command",
                        {
                            "cmd": "/app/.venv/bin/python -u -c \"import time; print('CANCEL_ME_BG', flush=True); time.sleep(60)\"",
                            "yield_time_ms": 300,
                        },
                    )
                    yield DoneEvent("toolUse", AssistantMessage([call], "fake", "test", "test", 0, "toolUse"))
                else:
                    bg_started.set()
                    await asyncio.Event().wait()

        registry = ToolRegistry()
        registry.register(self.exec_tool)
        runs = _Runs()
        model = Model(id="test", api="fake", provider="fake", context_window=100_000, max_tokens=4096)
        runner = AgentRunner(model, _Client(), BasicContextBuilder(), ToolExecutor(registry, allow_host_commands=True), _Convs(), runs)
        runner.scheduler = ToolScheduler(runs, max_concurrency=2, gates=())
        # Keep host_controller=False on runner's NetworkAudit check? No, test with real sandbox directly!
        runner.sandbox = self.sandbox
        # Mock only NetworkAudit.start so this test stays focused on bg cleanup on run cancel.
        from unittest.mock import AsyncMock, patch
        with patch("chagent.hostexec.network_audit.NetworkAudit.start", AsyncMock(return_value=True)), \
             patch("chagent.hostexec.network_audit.NetworkAudit.stop", AsyncMock(return_value=None)):
            task = asyncio.create_task(runner.run(session.id, "start bg then cancel"))
            await asyncio.wait_for(bg_started.wait(), 10.0)
            run_id = next(iter(statuses))
            self.assertTrue(runner.cancel(run_id))
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(statuses[run_id], "cancelled")
        self.assertNotIn(str(run_id), self.sandbox._run_containers)
        ps_after = await self._container_ps()
        self.assertNotIn("CANCEL_ME_BG", ps_after)

    async def test_detached_session_child_and_normal_child_zero_residue_on_release(self):
        """P1-2 audit repro: start_new_session=True child and normal child must leave zero residue."""
        import json

        script = self.root / "spawn_detached.py"
        script.write_text(
            "import json, os, subprocess, time\n"
            "normal = subprocess.Popen(['/bin/sleep', '30'])\n"
            "detached = subprocess.Popen(['/bin/sleep', '30'], start_new_session=True)\n"
            "print(json.dumps({'parent': os.getpid(), 'normal': normal.pid, 'detached': detached.pid}), flush=True)\n"
            "time.sleep(30)\n"
        )
        run_id = uuid4()
        ctx = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_id)
        res = await self.exec_tool.execute(
            "det1",
            {"cmd": f"/app/.venv/bin/python -u {script}", "yield_time_ms": 500},
            context=ctx,
        )
        self.assertFalse(res.is_error, res.content)
        self.assertTrue(res.details["running"])
        pid_info = json.loads(res.details["output"].strip().splitlines()[0])

        parent_ident = await self._proc_identity(pid_info["parent"])
        normal_ident = await self._proc_identity(pid_info["normal"])
        detached_ident = await self._proc_identity(pid_info["detached"])
        self.assertIsNotNone(parent_ident)
        self.assertIsNotNone(normal_ident)
        self.assertIsNotNone(detached_ident)
        self.assertEqual(detached_ident[0], "sleep")
        self.assertNotEqual(detached_ident[2], parent_ident[2], "Detached child must have its own session ID")

        stopped, ok = await self.sandbox.stop_run_bg(run_id)
        self.assertEqual((stopped, ok), (1, True))
        await self.sandbox.release(run_id)

        await self._assert_proc_gone(pid_info["parent"], parent_ident[1])
        await self._assert_proc_gone(pid_info["normal"], normal_ident[1])
        await self._assert_proc_gone(pid_info["detached"], detached_ident[1])

    async def test_multilevel_detached_descendants_and_process_stop_isolation(self):
        """P1-2: Multi-level detached descendants (incl. setsid) cleaned by process(stop) without hurting sibling bg."""
        import json

        tree_script = self.root / "multilevel.py"
        tree_script.write_text(
            "import json, os, subprocess, sys, time\n"
            "child_code = (\n"
            "    'import json, os, subprocess, time\\n'\n"
            "    'g = subprocess.Popen([\"setsid\", \"/bin/sleep\", \"30\"])\\n'\n"
            "    'g2 = subprocess.Popen([\"/bin/sleep\", \"30\"], start_new_session=True)\\n'\n"
            "    'print(json.dumps({\"child\": os.getpid(), \"grand1\": g.pid, \"grand2\": g2.pid}), flush=True)\\n'\n"
            "    'time.sleep(30)\\n'\n"
            ")\n"
            "c = subprocess.Popen([sys.executable, '-u', '-c', child_code], stdout=subprocess.PIPE, text=True, start_new_session=True)\n"
            "line = c.stdout.readline().strip()\n"
            "info = json.loads(line)\n"
            "info['parent'] = os.getpid()\n"
            "print(json.dumps(info), flush=True)\n"
            "time.sleep(30)\n"
        )
        run_id = uuid4()
        ctx = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run_id)

        res1 = await self.exec_tool.execute(
            "m1", {"cmd": f"/app/.venv/bin/python -u {tree_script}", "yield_time_ms": 800}, context=ctx,
        )
        res2 = await self.exec_tool.execute(
            "m2", {"cmd": f"/app/.venv/bin/python -u {tree_script}", "yield_time_ms": 800}, context=ctx,
        )
        self.assertTrue(res1.details["running"])
        self.assertTrue(res2.details["running"])
        info1 = json.loads(res1.details["output"].strip().splitlines()[0])
        info2 = json.loads(res2.details["output"].strip().splitlines()[0])

        idents1 = {k: await self._proc_identity(v) for k, v in info1.items()}
        idents2 = {k: await self._proc_identity(v) for k, v in info2.items()}
        for k, ident in idents1.items():
            self.assertIsNotNone(ident, f"bg1 {k} must be alive")
        for k, ident in idents2.items():
            self.assertIsNotNone(ident, f"bg2 {k} must be alive")

        # Stop only bg1 via process(action="stop"): all bg1 descendants must die, bg2 must stay alive!
        stop1 = await self.proc_tool.execute("k1", {"action": "stop", "process_id": res1.details["process_id"]}, context=ctx)
        self.assertTrue(stop1.details["cleanup_confirmed"])
        for k, pid in info1.items():
            await self._assert_proc_gone(pid, idents1[k][1])
        for k, pid in info2.items():
            still = await self._proc_identity(pid)
            self.assertIsNotNone(still, f"Sibling bg2 {k} (pid={pid}) must not be killed")
            self.assertEqual(still[1], idents2[k][1])

        # Releasing the run cleans up bg2 and all its multi-level detached descendants.
        await self.sandbox.release(run_id)
        for k, pid in info2.items():
            await self._assert_proc_gone(pid, idents2[k][1])

    async def test_early_parent_exit_and_timeout_clean_detached_descendants(self):
        """P1-2: Detached child whose parent exits early or times out must be reaped with zero residue."""
        # Case A: parent spawns detached sleep and exits immediately.
        early_script = self.root / "early_exit.py"
        early_script.write_text(
            "import subprocess\n"
            "p = subprocess.Popen(['/bin/sleep', '30'], start_new_session=True)\n"
            "print(p.pid, flush=True)\n"
        )
        run1 = uuid4()
        ctx1 = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run1)
        res1 = await self.exec_tool.execute(
            "e1", {"cmd": f"/app/.venv/bin/python -u {early_script}", "yield_time_ms": 500}, context=ctx1,
        )
        self.assertFalse(res1.is_error, res1.content)
        out1 = res1.details["output"].strip()
        if not out1 and res1.details.get("process_id"):
            r1 = await self.proc_tool.execute("er1", {"action": "read", "process_id": res1.details["process_id"], "since": 0, "wait_ms": 500}, context=ctx1)
            out1 = r1.details["output"].strip()
        early_child_pid = int(out1.splitlines()[0])
        await asyncio.sleep(0.2)
        await self.sandbox.release(run1)
        await self._assert_proc_gone(early_child_pid)

        # Case B: wall timeout kills parent AND detached child.
        timeout_script = self.root / "timeout_detached.py"
        timeout_script.write_text(
            "import subprocess, time\n"
            "p = subprocess.Popen(['/bin/sleep', '30'], start_new_session=True)\n"
            "print(p.pid, flush=True)\n"
            "time.sleep(30)\n"
        )
        self.sandbox.bg_wall_timeout = 0.6
        run2 = uuid4()
        ctx2 = ToolContext(workspace=self.root, session_id=uuid4(), run_id=run2)
        res2 = await self.exec_tool.execute(
            "t_det", {"cmd": f"/app/.venv/bin/python -u {timeout_script}", "yield_time_ms": 250}, context=ctx2,
        )
        self.assertTrue(res2.details["running"])
        child_pid = int(res2.details["output"].strip().splitlines()[0])
        child_ident = await self._proc_identity(child_pid)
        self.assertIsNotNone(child_ident)
        await asyncio.sleep(0.8)
        rt = await self.proc_tool.execute("rt_det", {"action": "read", "process_id": res2.details["process_id"], "since": 0}, context=ctx2)
        self.assertFalse(rt.details["running"])
        self.assertTrue(rt.details["timed_out"])
        await self._assert_proc_gone(child_pid, child_ident[1])
        await self.sandbox.release(run2)

    @unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
    async def test_p1_1_real_docker_pg_inspect_failure_injection_reap_and_rebuild(self):
        """P1-1 audit repros 1 & 2: injected inspect connection failure must NEVER clear isolation or reuse container ID."""
        from unittest.mock import patch
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.domain.messages import UserMessage
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate
        from chagent.storage.repositories import ConversationRepository, RunRepository

        schema = "chagent_p1_1_fault_" + uuid4().hex
        admin = await AsyncConnection.connect(os.environ["CHAGENT_TEST_DATABASE_URL"], autocommit=True)
        self.addAsyncCleanup(admin.close)
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        async def drop():
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addAsyncCleanup(drop)
        database = Database(Settings(database_url=make_conninfo(
            os.environ["CHAGENT_TEST_DATABASE_URL"], options=f"-c search_path={schema}")))
        self.addAsyncCleanup(database.close)
        await database.connect()
        await migrate(database)
        self.sandbox.database = database

        convs = ConversationRepository(database)
        runs = RunRepository(database)
        sid = await convs.create_session(self.root)
        ws_id = (await convs.get_session(sid)).workspace_id
        st = self.root.stat()
        async with database.connection() as conn:
            await conn.execute(
                "INSERT INTO workspace_bindings (workspace_id, host_path, device, inode, state) "
                "VALUES (%s, %s, %s, %s, 'active') ON CONFLICT DO NOTHING",
                (ws_id, str(self.root), st.st_dev, st.st_ino),
            )

        # Create real workspace container and record original ID.
        await self.sandbox.ensure_container(self.root)
        orig_id = await self._container_id()

        # Mark cleanup_pending and make eligible for idle reaping.
        await self.sandbox._mark_cleanup_pending(self.container_name)
        async with database.connection() as conn:
            await conn.execute(
                "UPDATE workspace_containers SET last_used_at = now() - interval '2 hours' WHERE workspace_id=%s",
                (ws_id,),
            )

        # --- Repro 1: reap_idle_containers with one injected inspect connection failure ---
        real_docker = self.sandbox._docker
        injected = {"done": False}

        async def fail_first_inspect(*args, **kwargs):
            if args and args[0] == "inspect" and not injected["done"]:
                injected["done"] = True
                return 1, "failed to connect to the docker API at unix:///var/run/docker.sock; connect: no such file or directory"
            return await real_docker(*args, **kwargs)

        with patch.object(self.sandbox, "_docker", side_effect=fail_first_inspect):
            reaped = await self.sandbox.reap_idle_containers(database, idle_seconds=60)
        self.assertEqual(reaped, 0)
        self.assertIn(self.container_name, self.sandbox._cleanup_pending)
        async with database.connection() as conn:
            cur = await conn.execute(
                "SELECT state, cleanup_pending FROM workspace_containers WHERE workspace_id=%s", (ws_id,))
            row = await cur.fetchone()
        self.assertTrue(row["cleanup_pending"])
        self.assertNotEqual(row["state"], "reaped")
        # Normal reuse is STILL blocked!
        with self.assertRaises(RuntimeError):
            await self.sandbox.ensure_container(self.root)
        self.assertEqual(await self._container_id(), orig_id)

        # --- Repro 2: rebuild_container with one injected inspect connection failure ---
        injected_rebuild = {"done": False}

        async def fail_first_rebuild_inspect(*args, **kwargs):
            if args and args[0] == "inspect" and not injected_rebuild["done"]:
                injected_rebuild["done"] = True
                return 1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
            return await real_docker(*args, **kwargs)

        epoch_before = self.sandbox._container_epochs.get(self.container_name, 0)
        with patch.object(self.sandbox, "_docker", side_effect=fail_first_rebuild_inspect):
            with self.assertRaisesRegex(RuntimeError, "Could not inspect workspace container before rebuild"):
                await self.sandbox.rebuild_container(self.root, ws_id, database)
        self.assertIn(self.container_name, self.sandbox._cleanup_pending)
        self.assertEqual(self.sandbox._container_epochs.get(self.container_name, 0), epoch_before)
        async with database.connection() as conn:
            cur = await conn.execute(
                "SELECT state, cleanup_pending FROM workspace_containers WHERE workspace_id=%s", (ws_id,))
            row = await cur.fetchone()
        self.assertTrue(row["cleanup_pending"])
        with self.assertRaises(RuntimeError):
            await self.sandbox.ensure_container(self.root)
        self.assertEqual(await self._container_id(), orig_id)

        # --- Docker recovers: real rebuild replaces container with a brand new container ID ---
        rebuilt_name = await self.sandbox.rebuild_container(self.root, ws_id, database)
        self.assertEqual(rebuilt_name, self.container_name)
        new_id = await self._container_id()
        self.assertNotEqual(new_id, orig_id, "Rebuilt container must have a new Docker container ID")
        self.assertNotIn(self.container_name, self.sandbox._cleanup_pending)
        async with database.connection() as conn:
            cur = await conn.execute(
                "SELECT state, cleanup_pending FROM workspace_containers WHERE workspace_id=%s", (ws_id,))
            row = await cur.fetchone()
        self.assertEqual(row["state"], "ready")
        self.assertFalse(row["cleanup_pending"])

        # --- Confirmed absent container recovers idempotently ---
        await self.sandbox._mark_cleanup_pending(self.container_name)
        code, out = await self.sandbox._docker("rm", "-f", self.container_name)
        self.assertEqual(code, 0, out)
        await self.sandbox.rebuild_container(self.root, ws_id, database)
        third_id = await self._container_id()
        self.assertNotEqual(third_id, new_id)
        self.assertNotIn(self.container_name, self.sandbox._cleanup_pending)

        # Verify a fresh run works cleanly in the recovered container.
        run_ok = await runs.begin(sid, UserMessage("ok", timestamp=1))
        ctx_ok = ToolContext(workspace=self.root, session_id=sid, run_id=run_ok)
        res_ok = await self.exec_tool.execute("ok1", {"cmd": "printf RECOVERED_OK", "timeout_ms": 10_000}, context=ctx_ok)
        self.assertFalse(res_ok.is_error, res_ok.content)
        self.assertIn("RECOVERED_OK", res_ok.details["output"])
        await runs.finish(run_ok, "completed")
        await self.sandbox.release(run_ok)

    @unittest.skipUnless(os.environ.get("CHAGENT_TEST_DATABASE_URL"), "Set CHAGENT_TEST_DATABASE_URL")
    async def test_p1_2_unconfirmed_bg_cleanup_enters_cleanup_pending_and_recovers_via_rebuild(self):
        """P1-2: Supervisor killed without phase=done -> cleanup_confirmed=False -> cleanup_pending -> rebuild."""
        from psycopg import AsyncConnection, sql
        from psycopg.conninfo import make_conninfo
        from chagent.domain.messages import UserMessage
        from chagent.storage.database import Database
        from chagent.storage.migrate import migrate
        from chagent.storage.repositories import ConversationRepository, RunRepository

        schema = "chagent_p1_2_fail_" + uuid4().hex
        admin = await AsyncConnection.connect(os.environ["CHAGENT_TEST_DATABASE_URL"], autocommit=True)
        self.addAsyncCleanup(admin.close)
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        async def drop():
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addAsyncCleanup(drop)
        database = Database(Settings(database_url=make_conninfo(
            os.environ["CHAGENT_TEST_DATABASE_URL"], options=f"-c search_path={schema}")))
        self.addAsyncCleanup(database.close)
        await database.connect()
        await migrate(database)
        self.sandbox.database = database

        convs = ConversationRepository(database)
        runs = RunRepository(database)
        sid = await convs.create_session(self.root)
        ws_id = (await convs.get_session(sid)).workspace_id
        run1 = await runs.begin(sid, UserMessage("fail-bg", timestamp=1))
        ctx1 = ToolContext(workspace=self.root, session_id=sid, run_id=run1)

        script = self.root / "supervised_target.py"
        script.write_text(
            "import os, time\n"
            "from pathlib import Path\n"
            "pid = os.getpid()\n"
            "sup = None\n"
            "while pid > 1:\n"
            "    ppid = int(Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[1])\n"
            "    cmd = Path(f'/proc/{ppid}/cmdline').read_bytes().decode(errors='replace')\n"
            "    if 'terminate_children' in cmd:\n"
            "        sup = ppid\n"
            "        break\n"
            "    pid = ppid\n"
            "print(sup, flush=True)\n"
            "time.sleep(30)\n"
        )
        res = await self.exec_tool.execute(
            "f1", {"cmd": f"/app/.venv/bin/python -u {script}", "yield_time_ms": 500}, context=ctx1,
        )
        self.assertTrue(res.details["running"])
        supervisor_pid = int(res.details["output"].strip().splitlines()[0])
        orig_id = await self._container_id()

        # SIGKILL the per-bg command_worker supervisor directly so it cannot confirm descendant cleanup!
        code, out = await self.sandbox._docker(
            "exec", self.container_name, "/app/.venv/bin/python", "-c",
            f"import os, signal; os.kill({supervisor_pid}, signal.SIGKILL)",
        )
        self.assertEqual(code, 0, out)
        await asyncio.sleep(0.15)

        stop_res = await self.proc_tool.execute("ks", {"action": "stop", "process_id": res.details["process_id"]}, context=ctx1)
        self.assertFalse(stop_res.details["cleanup_confirmed"])
        self.assertIn(self.container_name, self.sandbox._cleanup_pending)

        await runs.finish(run1, "failed", "bg cleanup unconfirmed")
        with self.assertRaises(RuntimeError):
            await self.sandbox.release(run1)
        self.assertNotIn(str(run1), self.sandbox._run_containers)

        # Normal reuse is blocked until explicit rebuild.
        with self.assertRaises(RuntimeError):
            await self.sandbox.ensure_container(self.root)

        await self.sandbox.rebuild_container(self.root, ws_id, database)
        self.assertNotEqual(await self._container_id(), orig_id)
        self.assertNotIn(self.container_name, self.sandbox._cleanup_pending)


if __name__ == "__main__":
    unittest.main()
