"""Unit tests for the persistent in-container command daemon and host client."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from chagent.hostexec.daemon_client import (
    ContainerDaemonClient,
    DaemonUnavailableError,
    command_daemon_source,
)
from chagent.tools.sandbox import Sandbox, SandboxSettings


@unittest.skipUnless(os.name == "posix", "POSIX command daemon")
class CommandDaemonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.client = ContainerDaemonClient([sys.executable, "-I", "-c", command_daemon_source()])

    async def asyncTearDown(self):
        await self.client.close()

    async def test_basic_execution_and_nonzero_exit(self):
        chunks = bytearray()
        res = await self.client.run(
            invocation="inv-1",
            argv=["/bin/sh", "-c", "printf hello; printf err >&2; exit 0"],
            cwd=str(self.root),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root)},
            control=str(self.root / "ctrl-1"),
            timeout_seconds=5.0,
            on_chunk=chunks.extend,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertFalse(res.timed_out)
        self.assertTrue(res.cleanup_confirmed)
        self.assertEqual(chunks.decode(), "helloerr")

        chunks2 = bytearray()
        res2 = await self.client.run(
            invocation="inv-2",
            argv=["/bin/sh", "-c", "exit 7"],
            cwd=str(self.root),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root)},
            control=str(self.root / "ctrl-2"),
            timeout_seconds=5.0,
            on_chunk=chunks2.extend,
        )
        self.assertEqual(res2.exit_code, 7)
        self.assertTrue(res2.cleanup_confirmed)

    async def test_concurrent_invocations_and_warm_throughput(self):
        await self.client.ensure_started()
        t0 = time.perf_counter()

        async def run_one(idx: int):
            buf = bytearray()
            res = await self.client.run(
                invocation=f"c-{idx}",
                argv=["/bin/sh", "-c", f"printf item-{idx}"],
                cwd=str(self.root),
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root)},
                control=str(self.root / f"ctrl-{idx}"),
                timeout_seconds=5.0,
                on_chunk=buf.extend,
            )
            return res, buf.decode()

        results = await asyncio.gather(*(run_one(i) for i in range(10)))
        elapsed_ms = (time.perf_counter() - t0) * 1000
        for i, (res, out) in enumerate(results):
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(out, f"item-{i}")
        # 10 warm invocations should complete well under 2 seconds total.
        self.assertLess(elapsed_ms, 2000)

    async def test_concurrent_exit_status_survives_early_output_close(self):
        async def run_one(code):
            result = await self.client.run(
                invocation=f"exit-{code}",
                argv=["/bin/sh", "-c", f"exec >/dev/null 2>&1; sleep .05; exit {code}"],
                cwd=str(self.root), env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
                control=str(self.root / f"ctrl-exit-{code}"), timeout_seconds=5,
                on_chunk=lambda _: None,
            )
            self.assertTrue(result.cleanup_confirmed)
            return result.exit_code

        codes = list(range(1, 17))
        self.assertEqual(await asyncio.gather(*(run_one(code) for code in codes)), codes)

    async def test_timeout_kills_process_group(self):
        chunks = bytearray()
        res = await self.client.run(
            invocation="inv-timeout",
            argv=[
                sys.executable, "-c",
                "import time; from pathlib import Path; time.sleep(0.5); Path('orphan').write_text('bad')",
            ],
            cwd=str(self.root),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root)},
            control=str(self.root / "ctrl-timeout"),
            timeout_seconds=0.08,
            on_chunk=chunks.extend,
        )
        self.assertTrue(res.timed_out)
        self.assertEqual(res.exit_code, 124)
        self.assertTrue(res.cleanup_confirmed)
        await asyncio.sleep(0.6)
        self.assertFalse((self.root / "orphan").exists())

    async def test_signal_cancellation_stops_invocation(self):
        sig = asyncio.Event()
        ready = asyncio.Event()

        def on_chunk(data: bytes):
            if b"ready" in data:
                ready.set()

        task = asyncio.create_task(self.client.run(
            invocation="inv-cancel",
            argv=[
                sys.executable, "-c",
                "import time; from pathlib import Path; print('ready', flush=True); "
                "time.sleep(0.6); Path('cancel-orphan').write_text('bad')",
            ],
            cwd=str(self.root),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root)},
            control=str(self.root / "ctrl-cancel"),
            timeout_seconds=5.0,
            on_chunk=on_chunk,
            signal=sig,
        ))
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        sig.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.7)
        self.assertFalse((self.root / "cancel-orphan").exists())
        # Daemon stays alive for subsequent calls after a cancelled invocation.
        self.assertTrue(self.client.alive)

    async def test_sandbox_run_in_daemon_falls_back_on_startup_failure(self):
        sandbox = Sandbox(SandboxSettings(containerized=True, host_controller=True))
        owner = uuid4()
        name = sandbox.container_name(self.root)
        sandbox._environments[name] = {"container_id": "cid", "image_id": "img", "image_stale": False}
        failing_client = ContainerDaemonClient(["/nonexistent-binary-for-test"])
        with patch.object(sandbox, "ensure_container", AsyncMock(return_value=name)), \
             patch("chagent.hostexec.daemon_client.ContainerDaemonClient.for_container", return_value=failing_client):
            result = await sandbox.run_in_daemon(
                ["true"], self.root, owner=owner, timeout_seconds=5.0, on_chunk=lambda _: None,
            )
        self.assertIsNone(result)
        self.assertNotIn(name, sandbox._daemons)
