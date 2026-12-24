"""Host-side async client for the persistent in-container command daemon."""

import asyncio
import base64
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Sequence

_DAEMON_SOURCE: str | None = None


def command_daemon_source() -> str:
    global _DAEMON_SOURCE
    if _DAEMON_SOURCE is None:
        from chagent.hostexec import command_daemon
        _DAEMON_SOURCE = Path(command_daemon.__file__).read_text()
    return _DAEMON_SOURCE


class DaemonUnavailableError(RuntimeError):
    """Raised when the persistent daemon cannot be started or exits mid-call."""


@dataclass(slots=True)
class DaemonExecResult:
    exit_code: int
    timed_out: bool
    cancelled: bool
    cleanup_confirmed: bool


class _PendingCall:
    __slots__ = ("on_chunk", "done")

    def __init__(self, on_chunk: Callable[[bytes], None], loop: asyncio.AbstractEventLoop):
        self.on_chunk = on_chunk
        self.done: asyncio.Future[DaemonExecResult] = loop.create_future()


class ContainerDaemonClient:
    """Manages one persistent ``command_daemon.py`` subprocess and multiplexes calls."""

    def __init__(self, argv: Sequence[str]):
        self._argv = list(argv)
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._pending: dict[str, _PendingCall] = {}
        self._pong: asyncio.Future[None] | None = None

    @classmethod
    def for_container(cls, container_name: str) -> "ContainerDaemonClient":
        from chagent.hostexec import command_worker
        # Load the same per-invocation supervisor used by the one-shot path.
        worker = Path(command_worker.__file__).read_text()
        return cls([
            "docker", "exec", "-i", container_name,
            "/app/.venv/bin/python", "-I", "-c", command_daemon_source(), worker,
        ])

    @property
    def alive(self) -> bool:
        return (self._process is not None and self._process.returncode is None
                and self._reader is not None and not self._reader.done())

    async def ensure_started(self, *, startup_timeout: float = 10.0) -> None:
        if self.alive:
            return
        async with self._start_lock:
            if self.alive:
                return
            await self._cleanup_dead()
            try:
                process = await asyncio.create_subprocess_exec(
                    *self._argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as error:
                raise DaemonUnavailableError(f"Could not start command daemon: {error}") from error
            self._process = process
            loop = asyncio.get_running_loop()
            self._pong = loop.create_future()
            self._reader = asyncio.create_task(self._read_loop(), name="chagent-cmd-daemon-reader")
            try:
                await self._send({"op": "ping"})
                await asyncio.wait_for(self._pong, timeout=startup_timeout)
            except BaseException as error:
                await self.close()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise DaemonUnavailableError("Command daemon failed startup handshake") from error
            finally:
                self._pong = None

    async def _send(self, payload: dict) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise DaemonUnavailableError("Command daemon is not running")
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                process.stdin.write(encoded)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as error:
                raise DaemonUnavailableError("Command daemon pipe closed") from error

    async def _read_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                kind = msg.get("type")
                if kind == "pong":
                    if self._pong is not None and not self._pong.done():
                        self._pong.set_result(None)
                    continue
                inv_id = msg.get("id")
                pending = self._pending.get(inv_id)
                if pending is None:
                    continue
                if kind == "output":
                    data = base64.b64decode(msg["data"])
                    if data:
                        pending.on_chunk(data)
                elif kind == "done":
                    if not pending.done.done():
                        pending.done.set_result(DaemonExecResult(
                            exit_code=int(msg.get("exit_code", 1)),
                            timed_out=bool(msg.get("timed_out", False)),
                            cancelled=bool(msg.get("cancelled", False)),
                            cleanup_confirmed=bool(msg.get("cleanup_confirmed", False)),
                        ))
                elif kind == "error":
                    if not pending.done.done():
                        pending.done.set_exception(OSError(msg.get("error", "Daemon execution error")))
        finally:
            error = DaemonUnavailableError("Command daemon exited unexpectedly")
            if self._pong is not None and not self._pong.done():
                self._pong.set_exception(error)
            for pending in list(self._pending.values()):
                if not pending.done.done():
                    pending.done.set_exception(error)

    async def run(
        self,
        *,
        invocation: str,
        argv: Sequence[str],
        cwd: str,
        env: dict[str, str],
        control: str,
        timeout_seconds: float,
        on_chunk: Callable[[bytes], None],
        signal: asyncio.Event | None = None,
    ) -> DaemonExecResult:
        await self.ensure_started()
        loop = asyncio.get_running_loop()
        pending = _PendingCall(on_chunk, loop)
        self._pending[invocation] = pending
        try:
            await self._send({
                "op": "run",
                "id": invocation,
                "cwd": cwd,
                "env": env,
                "control": control,
                "timeout": timeout_seconds,
                "argv": list(argv),
            })
            # Host wait includes a small grace margin beyond the in-container
            # timeout so the daemon itself reports timed_out + cleanup_confirmed.
            host_timeout = timeout_seconds + 6.0
            cancel_task = asyncio.create_task(signal.wait()) if signal is not None else None
            try:
                if cancel_task is None:
                    return await asyncio.wait_for(asyncio.shield(pending.done), timeout=host_timeout)
                done, _ = await asyncio.wait(
                    {pending.done, cancel_task}, timeout=host_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_task in done and not pending.done.done():
                    raise asyncio.CancelledError()
                if pending.done not in done:
                    raise TimeoutError()
                return await pending.done
            except TimeoutError:
                await self._cancel_and_wait(invocation, pending)
                return DaemonExecResult(exit_code=124, timed_out=True, cancelled=False,
                                        cleanup_confirmed=pending.done.done() and not pending.done.exception()
                                        and pending.done.result().cleanup_confirmed)
            except asyncio.CancelledError:
                await self._cancel_and_wait(invocation, pending)
                raise
            finally:
                if cancel_task is not None:
                    cancel_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await cancel_task
        finally:
            self._pending.pop(invocation, None)

    async def _cancel_and_wait(self, invocation: str, pending: _PendingCall) -> None:
        with suppress(DaemonUnavailableError):
            await self._send({"op": "cancel", "id": invocation})
        with suppress(TimeoutError, DaemonUnavailableError, OSError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(pending.done), timeout=8.0)

    async def _cleanup_dead(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with suppress(BaseException):
                await self._reader
            self._reader = None
        if self._process is not None:
            if self._process.returncode is None:
                with suppress(ProcessLookupError):
                    self._process.kill()
            with suppress(BaseException):
                await self._process.wait()
            self._process = None

    async def close(self) -> None:
        process = self._process
        if process is not None and process.returncode is None:
            with suppress(DaemonUnavailableError):
                await self._send({"op": "shutdown"})
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                with suppress(BaseException):
                    await process.wait()
        await self._cleanup_dead()
