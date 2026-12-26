"""Focused checks for per-run scratch and persistent site identity."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from chagent.tools.sandbox import ContainerPresence, Sandbox, SandboxSettings
from chagent.tools.site import SiteTool
from chagent.tools.context import ToolContext
from chagent.web.workspace_api import workspace_site
from chagent.web.runtime import WebRuntime
from chagent.config import Settings


class ContainerLifecycleTests(TestCase):
    def test_idle_timeout_configuration(self):
        self.assertEqual(Settings.from_env({"CHAGENT_CONTAINER_IDLE_SECONDS": "0"}).container_idle_seconds, 0)
        with self.assertRaisesRegex(ValueError, "CHAGENT_CONTAINER_IDLE_SECONDS"):
            Settings(container_idle_seconds=-1)

    def test_command_uses_private_scratch_and_release_removes_it(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            owner = uuid4()
            with TemporaryDirectory() as directory:
                root = Path(directory)
                with patch.object(sandbox, "ensure_container", AsyncMock(return_value="chagent-ws-test")), \
                     patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))) as docker:
                    argv, _ = await sandbox.wrap(["true"], root, owner=owner)
                    scratch = f"/tmp/chagent-run-{owner}"
                    self.assertIn("HOME=" + scratch, argv)
                    self.assertIn("TMPDIR=" + scratch, argv)
                    self.assertEqual(argv[-1], "true")
                    self.assertIn(scratch + "/calls/", argv[-3])
                    self.assertIn("run", argv)
                    await sandbox.release(owner)
                    docker.assert_awaited_once_with("exec", "chagent-ws-test", "rm", "-rf", "--", scratch)
        asyncio.run(check())

    def test_site_state_falls_back_to_pre_upgrade_location(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            tool = SiteTool(sandbox, None)
            payload = '{"state":"running","worker_pid":39,"actual_port":8000}'
            stat = "39 (python) S " + "0 " * 18 + "999 "
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                    (1, "No such file or directory"),   # /cache/site/... is absent
                    (0, payload),                        # the old /tmp file is not
                    (0, stat)])):
                state = await tool._state("chagent-ws-test")
            self.assertEqual(state["state"], "running")
        asyncio.run(check())

    def test_site_pid_reuse_is_stopped(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            tool = SiteTool(sandbox, None)
            payload = '{"state":"running","worker_pid":42,"worker_start":"123"}'
            stat = "42 (python) S " + "0 " * 18 + "999 "
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[(0, payload), (0, stat)])):
                state = await tool._state("chagent-ws-test")
            self.assertEqual(state["state"], "stopped")
        asyncio.run(check())

    def test_recovery_only_removes_terminal_runs(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            completed, active, missing = uuid4(), uuid4(), uuid4()

            class Cursor:
                async def fetchall(self):
                    return [{"id": completed}]

                async def fetchone(self):
                    return None

            class Connection:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return None

                async def execute(self, statement, values):
                    if "SELECT id FROM runs" in statement:
                        self_candidates.extend(values[0])
                    return Cursor()

            class Database:
                def connection(self):
                    return Connection()

            self_candidates = []
            listing = "\n".join(f"chagent-run-{owner}" for owner in (completed, active, missing))
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                (0, "chagent-ws-" + "a" * 20), (0, listing), (0, "")])) as docker:
                removed = await sandbox.reap_terminal_scratch(Database())
            self.assertEqual(removed, 1)
            self.assertEqual(set(self_candidates), {completed, active, missing})
            self.assertEqual(docker.await_args_list[-1].args[-1], f"/tmp/chagent-run-{completed}")
        asyncio.run(check())

    def test_site_status_does_not_start_stopped_container(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))

            class Connection:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return None

                async def execute(self, *args):
                    return None

            class Database:
                def connection(self):
                    return Connection()

            with TemporaryDirectory() as directory:
                tool = SiteTool(sandbox, Database())
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "false"))), \
                     patch.object(sandbox, "container_detail", AsyncMock(return_value={"image_stale": False})), \
                     patch.object(sandbox, "ensure_container", AsyncMock()) as ensure:
                    result = await tool.execute("status", {"action": "status"},
                                                context=ToolContext(workspace=Path(directory)))
                self.assertEqual(result.details["service"]["state"], "stopped")
                ensure.assert_not_awaited()
        asyncio.run(check())

    def test_web_site_status_skips_execution_preflight(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))

            class Connection:
                async def __aenter__(self): return self
                async def __aexit__(self, *args): return None
                async def execute(self, *args): return None

            class Database:
                def connection(self): return Connection()

            with TemporaryDirectory() as directory:
                root, workspace_id = Path(directory), uuid4()
                tool = SiteTool(sandbox, Database())
                current = SimpleNamespace(
                    roots={root}, _workspace_ids={root: workspace_id},
                    workspace_path=lambda identity: root if identity == workspace_id else None,
                    settings=SimpleNamespace(execution_profile="host-controller"),
                    workspace_id=AsyncMock(), require_programming=AsyncMock(),
                    runner=SimpleNamespace(tools=SimpleNamespace(registry=SimpleNamespace(get=lambda _: tool))))
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "false"))), \
                     patch.object(sandbox, "container_detail", AsyncMock(return_value={"image_stale": False})), \
                     patch.object(sandbox, "ensure_container", AsyncMock()) as ensure:
                    result = await workspace_site(workspace_id, current)
                self.assertEqual(result["service"]["state"], "stopped")
                current.workspace_id.assert_awaited_once_with(root)
                current.require_programming.assert_not_awaited()
                ensure.assert_not_awaited()
        asyncio.run(check())

    def test_active_run_lease_prevents_idle_reaping(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            with TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                name, workspace_id = sandbox.container_name(root), uuid4()
                stat = root.stat()

                class Cursor:
                    async def fetchall(self):
                        return [{"workspace_id": workspace_id, "container_name": name,
                                 "host_path": str(root), "device": stat.st_dev, "inode": stat.st_ino}]

                class Connection:
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def execute(self, *args): return Cursor()

                class Database:
                    def connection(self): return Connection()

                sandbox._run_containers[str(uuid4())] = name
                with patch.object(sandbox, "_docker", AsyncMock()) as docker:
                    self.assertEqual(await sandbox.reap_idle_containers(Database(), 1), 0)
                    sandbox._run_containers.clear()
                    async with sandbox.use(root):
                        self.assertEqual(await sandbox.reap_idle_containers(Database(), 1), 0)
                docker.assert_not_awaited()
        asyncio.run(check())

    def test_command_startup_lease_blocks_gc_during_ensure(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            with TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                name, workspace_id, owner = sandbox.container_name(root), uuid4(), uuid4()
                stat = root.stat()
                entered, proceed = asyncio.Event(), asyncio.Event()

                async def slow_ensure(_root):
                    entered.set()
                    await proceed.wait()
                    return name

                class Cursor:
                    async def fetchall(self):
                        return [{"workspace_id": workspace_id, "container_name": name,
                                 "host_path": str(root), "device": stat.st_dev, "inode": stat.st_ino}]

                class Connection:
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def execute(self, *args): return Cursor()

                class Database:
                    def connection(self): return Connection()

                with patch.object(sandbox, "ensure_container", side_effect=slow_ensure), \
                     patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))) as docker:
                    startup = asyncio.create_task(sandbox.wrap(["true"], root, owner=owner))
                    await entered.wait()
                    self.assertEqual(await sandbox.reap_idle_containers(Database(), 1), 0)
                    docker.assert_not_awaited()
                    proceed.set()
                    await startup
                    await sandbox.release(owner)
        asyncio.run(check())

    def test_container_deleted_by_another_controller_is_not_an_error(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            name = "chagent-ws-" + "a" * 20
            failure = "Could not reap orphan container: "
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                    (1, f"Error: No such container: {name}"), (1, "no such object")])):
                await sandbox._remove_container(name, failure)
            # The other controller is mid-removal: the container survives one look
            # and is gone on the next, which is not a failure of this cycle.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                    (1, "removal of container is already in progress"),
                    (0, "sha256:abc"), (1, "no such object")])), \
                 patch("chagent.tools.sandbox.asyncio.sleep", AsyncMock()) as sleep:
                await sandbox._remove_container(name, failure)
            sleep.assert_awaited_once()
            # A container that is still there after the wait is a real failure.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                    (1, "device or resource busy")] + [(0, "sha256:abc")] * 10)), \
                 patch("chagent.tools.sandbox.asyncio.sleep", AsyncMock()):
                with self.assertRaisesRegex(RuntimeError, "Could not reap orphan container"):
                    await sandbox._remove_container(name, failure)
        asyncio.run(check())

    def test_orphan_cycle_continues_after_losing_the_delete_race(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))

            def details(path):
                h = hashlib.sha256(os.fsencode(path)).hexdigest()
                return h, json.dumps({
                    "Mounts": [{"Type": "bind", "Source": path, "Destination": path, "RW": True},
                               {"Type": "volume", "Destination": "/cache"}],
                    "Config": {"Labels": {"chagent.workspace": h}}, "State": {"Running": True}})

            first_hash, first = details("/private/tmp/orphan-first")
            second_hash, second = details("/private/tmp/orphan-second")
            names = ["chagent-ws-" + first_hash[:20], "chagent-ws-" + second_hash[:20]]
            inspections = {names[0]: first, names[1]: second}
            gone = set()

            async def docker(*args):
                if args[:2] == ("ps", "-a"):
                    return 0, "\n".join(names)
                if args[0] == "inspect":
                    return (1, "no such object") if args[1] in gone else (0, inspections[args[1]])
                if args[0] == "exec" and args[-2:] == ("-1", "/tmp"):
                    return 0, ""
                if args[0] == "exec":
                    return 1, ""
                if args[0] == "top":
                    return 0, "PID CMD\n1 sleep infinity"
                if args[0] == "rm":
                    gone.add(args[-1])
                    # The first delete loses to a faster controller.
                    return (1, "Error: No such container") if args[-1] == names[0] else (0, "")
                raise AssertionError(args)

            class Cursor:
                async def fetchone(self): return None

            class Connection:
                async def __aenter__(self): return self
                async def __aexit__(self, *args): return None
                async def execute(self, *args): return Cursor()

            class Database:
                def connection(self): return Connection()

            with patch.object(sandbox, "_docker", AsyncMock(side_effect=docker)):
                self.assertEqual(await sandbox.reap_orphan_containers(Database()), 2)
        asyncio.run(check())

    def test_orphans_are_previewed_for_one_gc_interval(self):
        async def check():
            sandbox = SimpleNamespace(
                reap_terminal_scratch=AsyncMock(), reap_idle_containers=AsyncMock(),
                reap_orphan_containers=AsyncMock())
            runtime = object.__new__(WebRuntime)
            runtime.runner = SimpleNamespace(sandbox=sandbox, runs=SimpleNamespace(database=object()))
            runtime.settings = SimpleNamespace(container_idle_seconds=1)
            sleeps = []

            async def advance(seconds):
                sleeps.append(seconds)
                if len(sleeps) == 3:
                    raise asyncio.CancelledError()

            with patch("chagent.web.runtime.asyncio.sleep", side_effect=advance):
                with self.assertRaises(asyncio.CancelledError):
                    await runtime._reap_scratch()
            self.assertEqual(sleeps, [5, 300, 300])
            self.assertEqual(sandbox.reap_terminal_scratch.await_count, 2)
            self.assertEqual(sandbox.reap_orphan_containers.await_count, 1)
        asyncio.run(check())

    def test_wrap_caches_container_readiness_per_run_and_clean_exit_skips_stop(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            owner = uuid4()
            with TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                name = sandbox.container_name(root)
                sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
                with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)) as ensure, \
                     patch.object(sandbox, "_docker", AsyncMock(return_value=(0, ""))) as docker:
                    records = []
                    for _ in range(5):
                        _, rec = await sandbox.wrap(["true"], root, owner=owner)
                        records.append(rec)
                    self.assertEqual(ensure.await_count, 1)
                    # Clean exit confirms cleanup without spawning docker exec ... stop
                    await sandbox.finish_invocation(records[0], clean_exit=True)
                    self.assertTrue(records[0]["cleanup_confirmed"])
                    docker.assert_not_awaited()
                    # Non-clean exit still runs docker exec ... stop
                    await sandbox.finish_invocation(records[1], clean_exit=False)
                    self.assertTrue(records[1]["cleanup_confirmed"])
                    self.assertEqual(docker.await_count, 1)
                    self.assertEqual(docker.await_args.args[:2], ("exec", name))
                    # Release clears per-run verification cache
                    await sandbox.release(owner)
                    self.assertNotIn(str(owner), sandbox._verified_runs)
        asyncio.run(check())

    def test_image_stale_caches_docker_image_inspect_within_ttl(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "sha256:abc\n"))) as docker:
                self.assertFalse(await sandbox.image_stale("sha256:abc"))
                self.assertTrue(await sandbox.image_stale("sha256:other"))
                self.assertFalse(await sandbox.image_stale("sha256:abc"))
                self.assertEqual(docker.await_count, 1)
        asyncio.run(check())

    def test_inspect_container_presence_classification(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            name = "chagent-ws-" + "b" * 20

            # Confirmed absent variants
            for msg in (
                f"error: no such object: {name}\n",
                f"Error: No such object: {name}",
                f"Error response from daemon: No such container: {name}",
                "no such object",
            ):
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(1, msg))):
                    res = await sandbox._inspect_container(name)
                self.assertEqual(res.presence, ContainerPresence.ABSENT, msg)

            # Daemon connection failure, permission error, internal error, empty output, wrong target -> UNKNOWN
            for msg in (
                "failed to connect to the docker API at unix:///var/run/docker.sock; connect: no such file or directory",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
                "permission denied while trying to connect to the Docker daemon socket",
                "Error response from daemon: Internal Server Error",
                "error: no such object: chagent-ws-" + "c" * 20,
                "",
            ):
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(1, msg))):
                    res = await sandbox._inspect_container(name)
                self.assertEqual(res.presence, ContainerPresence.UNKNOWN, msg)

            # Timeout exception -> UNKNOWN
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=RuntimeError("Docker operation timed out"))):
                res = await sandbox._inspect_container(name)
            self.assertEqual(res.presence, ContainerPresence.UNKNOWN)
            self.assertIn("timed out", res.error)

            # Confirmed exists
            with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, json.dumps({"Id": "cid-1"})))):
                res = await sandbox._inspect_container(name)
            self.assertEqual(res.presence, ContainerPresence.EXISTS)
            self.assertEqual(res.details["Id"], "cid-1")
        asyncio.run(check())

    def test_remove_container_rejects_unknown_inspect_after_rm_failure(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            name = "chagent-ws-" + "d" * 20
            failure = "Could not remove old workspace container: "

            # rm fails + inspect returns connection error -> MUST raise, never treat as absent.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                (1, "failed to connect to the docker API"),
                (1, "failed to connect to the docker API at unix:///var/run/docker.sock; connect: no such file or directory"),
            ])):
                with self.assertRaisesRegex(RuntimeError, "Could not remove old workspace container"):
                    await sandbox._remove_container(name, failure)

            # rm fails + inspect times out -> MUST raise.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                (1, "daemon timeout"),
                RuntimeError("Docker operation timed out"),
            ])):
                with self.assertRaisesRegex(RuntimeError, "Could not remove old workspace container"):
                    await sandbox._remove_container(name, failure)

            # rm fails + inspect returns permission denied -> MUST raise.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                (1, "permission denied"),
                (1, "permission denied while trying to connect to the Docker daemon socket"),
            ])):
                with self.assertRaisesRegex(RuntimeError, "Could not remove old workspace container"):
                    await sandbox._remove_container(name, failure)

            # rm fails + inspect confirms container absent -> idempotent success.
            with patch.object(sandbox, "_docker", AsyncMock(side_effect=[
                (1, f"Error response from daemon: No such container: {name}"),
                (1, f"error: no such object: {name}"),
            ])):
                await sandbox._remove_container(name, failure)
        asyncio.run(check())

    def test_ensure_and_detail_reject_unknown_inspect_without_misclassifying_absent(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            with TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(1, "permission denied while trying to connect to the Docker daemon socket"))):
                    with self.assertRaisesRegex(RuntimeError, "Could not inspect workspace container"):
                        await sandbox.ensure_container(root)
                    with self.assertRaisesRegex(RuntimeError, "Could not inspect workspace container"):
                        await sandbox.container_detail(root)
        asyncio.run(check())

    def test_rebuild_and_idle_reap_preserve_isolation_on_unknown_inspect(self):
        async def check():
            sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
            with TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                name = sandbox.container_name(root)
                ws_id = uuid4()
                stat = root.stat()
                sandbox._cleanup_pending.add(name)
                sandbox._container_epochs[name] = 3
                sandbox._bg_attempted["run-old"] = (name, 3, {"inst-1"})
                db_updates = []

                class Cursor:
                    def __init__(self, mode):
                        self.mode = mode
                    async def fetchall(self):
                        return [{"workspace_id": ws_id, "container_name": name,
                                 "host_path": str(root), "device": stat.st_dev, "inode": stat.st_ino}]
                    async def fetchone(self):
                        if self.mode == "rebuild_guard":
                            return {"active_run": False, "active_site": False}
                        if self.mode == "reap_guard":
                            return {"expired": True, "cleanup_pending": True, "active_run": False, "active_site": False}
                        return None

                class Connection:
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def execute(self, stmt, params=None):
                        if stmt.strip().startswith("UPDATE"):
                            db_updates.append((stmt, params))
                        if "AS active_run" in stmt and "AS expired" in stmt:
                            return Cursor("reap_guard")
                        if "AS active_run" in stmt:
                            return Cursor("rebuild_guard")
                        return Cursor("list")

                class Database:
                    def connection(self): return Connection()

                db = Database()

                # 1. Idle reap with connection failure -> reaped=0, isolation & epoch & DB untouched.
                with patch.object(sandbox, "_docker", AsyncMock(return_value=(1, "Cannot connect to the Docker daemon"))):
                    reaped = await sandbox.reap_idle_containers(db, 60)
                self.assertEqual(reaped, 0)
                self.assertIn(name, sandbox._cleanup_pending)
                self.assertEqual(sandbox._container_epochs[name], 3)
                self.assertIn("run-old", sandbox._bg_attempted)
                self.assertEqual(db_updates, [])

                # 2. Explicit rebuild with connection failure -> raises, isolation & epoch & DB untouched.
                async def rebuild_docker(*args, **kwargs):
                    if args[:2] == ("image", "inspect"):
                        return 0, "sha256:img\n"
                    return 1, "failed to connect to the docker API at unix:///var/run/docker.sock"

                with patch.object(sandbox, "_docker", side_effect=rebuild_docker):
                    with self.assertRaisesRegex(RuntimeError, "Could not inspect workspace container before rebuild"):
                        await sandbox.rebuild_container(root, ws_id, db)
                self.assertIn(name, sandbox._cleanup_pending)
                self.assertEqual(sandbox._container_epochs[name], 3)
                self.assertIn("run-old", sandbox._bg_attempted)
                self.assertEqual(db_updates, [])

                # 3. Confirmed ABSENT -> rebuild idempotently clears isolation and advances epoch.
                async def absent_docker(*args, **kwargs):
                    if args[:2] == ("image", "inspect"):
                        return 0, "sha256:img\n"
                    return 1, f"error: no such object: {name}"

                with patch.object(sandbox, "_docker", side_effect=absent_docker), \
                     patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)):
                    rebuilt = await sandbox.rebuild_container(root, ws_id, db)
                self.assertEqual(rebuilt, name)
                self.assertNotIn(name, sandbox._cleanup_pending)
                self.assertEqual(sandbox._container_epochs[name], 4)
                self.assertNotIn("run-old", sandbox._bg_attempted)
                self.assertTrue(any("state='reaped',cleanup_pending=false" in stmt for stmt, _ in db_updates))
        asyncio.run(check())
