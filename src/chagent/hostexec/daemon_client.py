"""Host-side async client for the persistent in-container command daemon."""

import asyncio
import base64
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import json
from pathlib import Path
from time import monotonic
from typing import Sequence
from uuid import uuid4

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


@dataclass(slots=True)
class BgReadResult:
    process_id: str
    running: bool
    exit_code: int | None
    timed_out: bool
    stopped: bool
    cursor: int
    window_start: int
    dropped: int
    next_cursor: int
    missed: int | None
    output: str


@dataclass(slots=True)
class BgStopResult:
    process_id: str
    exit_code: int | None
    cleanup_confirmed: bool
    cursor: int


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
        self._rpc: dict[str, asyncio.Future[dict]] = {}
        self._pong: asyncio.Future[str] | None = None
        self._instance_id: str | None = None
        self._generation: int = 0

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

    @property
    def instance_id(self) -> str | None:
        return self._instance_id if self.alive else None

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
                daemon_id = await asyncio.wait_for(self._pong, timeout=startup_timeout)
                self._generation += 1
                self._instance_id = f"{daemon_id}:{self._generation}:{id(self)}"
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
                        self._pong.set_result(str(msg.get("daemon_id") or uuid4().hex))
                    continue
                req_id = msg.get("req_id")
                if req_id is not None:
                    fut = self._rpc.pop(req_id, None)
                    if fut is not None and not fut.done():
                        if kind == "bg_error":
                            fut.set_exception(RuntimeError(msg.get("error", "Background process error")))
                        else:
                            fut.set_result(msg)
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
            for fut in list(self._rpc.values()):
                if not fut.done():
                    fut.set_exception(error)
            self._rpc.clear()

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

    async def _rpc_call(self, payload: dict, *, timeout: float = 15.0) -> dict:
        await self.ensure_started()
        req_id = uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._rpc[req_id] = fut
        try:
            await self._send({**payload, "req_id": req_id})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._rpc.pop(req_id, None)

    async def start_bg(
        self,
        *,
        process_id: str,
        run_id: str,
        argv: Sequence[str],
        cwd: str,
        env: dict[str, str],
        control: str | None = None,
        timeout_seconds: float = 600.0,
        max_output_bytes: int = 1_048_576,
    ) -> int:
        payload = {
            "op": "start_bg",
            "id": process_id,
            "run_id": str(run_id),
            "cwd": cwd,
            "env": env,
            "argv": list(argv),
            "timeout": float(timeout_seconds),
            "max_output_bytes": int(max_output_bytes),
        }
        if control is not None:
            payload["control"] = control
        resp = await self._rpc_call(payload)
        return int(resp["pid"])

    async def read_bg(
        self,
        *,
        process_id: str,
        run_id: str,
        since: int = 0,
        wait_ms: int = 0,
        max_bytes: int = 65536,
    ) -> BgReadResult:
        deadline = monotonic() + max(0, wait_ms) / 1000.0
        while True:
            resp = await self._rpc_call({
                "op": "read_bg",
                "id": process_id,
                "run_id": str(run_id),
                "since": int(since),
                "max_bytes": int(max_bytes),
            })
            raw = base64.b64decode(resp.get("data", ""))
            result = BgReadResult(
                process_id=str(resp["id"]),
                running=bool(resp["running"]),
                exit_code=resp.get("exit_code"),
                timed_out=bool(resp.get("timed_out", False)),
                stopped=bool(resp.get("stopped", False)),
                cursor=int(resp.get("cursor", 0)),
                window_start=int(resp.get("window_start", 0)),
                dropped=int(resp.get("dropped", 0)),
                next_cursor=int(resp.get("next_cursor", 0)),
                missed=resp.get("missed"),
                output=raw.decode("utf-8", errors="replace"),
            )
            if raw or not result.running or monotonic() >= deadline:
                return result
            await asyncio.sleep(min(0.05, max(0.005, deadline - monotonic())))

    async def stop_bg(self, *, process_id: str, run_id: str) -> BgStopResult:
        resp = await self._rpc_call({
            "op": "stop_bg",
            "id": process_id,
            "run_id": str(run_id),
        })
        return BgStopResult(
            process_id=str(resp["id"]),
            exit_code=resp.get("exit_code"),
            cleanup_confirmed=bool(resp.get("cleanup_confirmed", False)),
            cursor=int(resp.get("cursor", 0)),
        )

    async def list_bg(self, *, run_id: str) -> list[dict]:
        if not self.alive:
            return []
        resp = await self._rpc_call({
            "op": "list_bg",
            "run_id": str(run_id),
        }, timeout=10.0)
        return list(resp.get("processes") or [])

    async def stop_run_bg(self, *, run_id: str) -> tuple[int, bool]:
        if not self.alive:
            raise DaemonUnavailableError("Command daemon is not running")
        resp = await self._rpc_call({
            "op": "stop_run_bg",
            "run_id": str(run_id),
        }, timeout=30.0)
        return int(resp.get("stopped", 0)), bool(resp.get("cleanup_confirmed", False))

    async def _cancel_and_wait(self, invocation: str, pending: _PendingCall) -> None:
        with suppress(DaemonUnavailableError):
            await self._send({"op": "cancel", "id": invocation})
        with suppress(TimeoutError, DaemonUnavailableError, OSError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(pending.done), timeout=8.0)

    async def _cleanup_dead(self) -> None:
        self._instance_id = None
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
