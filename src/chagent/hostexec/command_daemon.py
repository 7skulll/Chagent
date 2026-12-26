"""Persistent in-container command daemon communicating via framed JSON-lines.

Avoids per-command ``docker exec`` by keeping one selector loop per container. Linux
containers run a separate child subreaper per invocation so descendants that
create new sessions remain attributable even when commands overlap.
"""
import base64
import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
import uuid


CHUNK_SIZE = 8192


def _enable_subreaper():
    if sys.platform != "linux":
        return
    try:
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)
    except OSError:
        pass


def _write_json(obj):
    line = json.dumps(obj, separators=(",", ":")) + "\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def _linux_session_pids(sid):
    if sys.platform != "linux":
        return []
    found = []
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            parts = (entry / "stat").read_text().rsplit(") ", 1)[1].split()
            if int(parts[3]) == sid:
                found.append(int(entry.name))
        except (OSError, ValueError, IndexError):
            pass
    return found


def _kill_invocation(proc):
    pid = proc.pid
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        # Only Popen may reap its own leader. A global wait steals sibling statuses.
        if proc.poll() is not None:
            survivors = _linux_session_pids(pid)
            if not survivors:
                return True
            for spid in survivors:
                try:
                    if os.waitpid(spid, os.WNOHANG)[0]:
                        continue
                except ChildProcessError:
                    pass
                try:
                    os.kill(spid, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.01)
    try:
        proc.poll()
    except OSError:
        pass
    return proc.poll() is not None and not _linux_session_pids(pid)


class _Invocation:
    __slots__ = ("id", "proc", "control", "deadline", "timed_out", "cancelled", "eof")

    def __init__(self, inv_id, proc, control, deadline):
        self.id = inv_id
        self.proc = proc
        self.control = control
        self.deadline = deadline
        self.timed_out = False
        self.cancelled = False
        self.eof = False


class _BgProcess:
    __slots__ = (
        "id", "run_id", "proc", "control", "supervised", "deadline", "started", "window",
        "buf", "window_start", "cursor", "dropped",
        "eof", "exit_code", "timed_out", "stopped", "cleanup_confirmed",
    )

    def __init__(self, proc_id, run_id, proc, deadline, window, *, control=None, supervised=False):
        self.id = proc_id
        self.run_id = run_id
        self.proc = proc
        self.control = control
        self.supervised = supervised
        self.deadline = deadline
        self.started = time.monotonic()
        self.window = max(1024, int(window))
        self.buf = bytearray()
        self.window_start = 0
        self.cursor = 0
        self.dropped = 0
        self.eof = False
        self.exit_code = None
        self.timed_out = False
        self.stopped = False
        self.cleanup_confirmed = False

    def feed(self, data: bytes) -> None:
        if not data:
            return
        self.buf.extend(data)
        self.cursor += len(data)
        overflow = len(self.buf) - self.window
        if overflow > 0:
            del self.buf[:overflow]
            self.window_start += overflow
            self.dropped += overflow

    def read_since(self, since: int, max_bytes: int = 65536) -> tuple[bytes, int, int | None]:
        since = max(0, min(int(since), self.cursor))
        missed = self.window_start if since < self.window_start else None
        start = max(since, self.window_start)
        rel = start - self.window_start
        chunk = bytes(self.buf[rel:rel + max_bytes])
        return chunk, start + len(chunk), missed


def _save_state(control_dir, payload):
    if not control_dir:
        return
    try:
        folder = Path(control_dir)
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        tmp = folder / "state.tmp"
        tmp.write_text(json.dumps(payload))
        tmp.replace(folder / "state.json")
    except OSError:
        pass


def _signal_worker_stop(control, proc):
    """Signal a command_worker supervisor without racing its startup handler registration."""
    if control:
        folder = Path(control)
        try:
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            (folder / "cancel").touch()
        except OSError:
            pass
        state_path = folder / "state.json"
        # Wait briefly for either state.json (meaning SIGTERM handler is installed)
        # or early exit (meaning the worker observed the cancel file before spawn).
        wait_until = time.monotonic() + 0.5
        while proc.poll() is None and not state_path.exists() and time.monotonic() < wait_until:
            time.sleep(0.01)
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def _finish_worker(inv):
    # The invocation supervisor owns its descendants and its state file.
    # Never waitpid(-1) here: that could consume a sibling's exit status.
    try:
        if inv.timed_out or inv.cancelled:
            _signal_worker_stop(inv.control, inv.proc)
        inv.proc.wait(timeout=6)
        state = json.loads((Path(inv.control) / "state.json").read_text())
        if state.get("pid") != inv.proc.pid or state.get("phase") != "done":
            return False
        inv.timed_out |= bool(state.get("timed_out"))
        return True
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _finish_worker_bg(bg, *, kill: bool = False):
    """Finish a supervised background process and verify subreaper cleanup confirmation."""
    try:
        if kill:
            _signal_worker_stop(bg.control, bg.proc)
        bg.proc.wait(timeout=6 if kill else 2)
        state = json.loads((Path(bg.control) / "state.json").read_text())
        if state.get("pid") != bg.proc.pid or state.get("phase") != "done":
            return False, None
        bg.timed_out |= bool(state.get("timed_out"))
        return True, state
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if bg.proc.poll() is None:
            try:
                bg.proc.kill()
            except OSError:
                pass
            try:
                bg.proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return False, None


def main():
    daemon_id = uuid.uuid4().hex
    worker = sys.argv[1] if len(sys.argv) > 1 else None
    # Always enable subreaper on Linux so background process grandchildren
    # (e.g. /bin/sh -c spawning a server) reparent to this daemon and are reaped
    # cleanly by _kill_invocation() instead of becoming zombies under PID 1.
    _enable_subreaper()
    sel = selectors.DefaultSelector()
    stdin_fd = sys.stdin.fileno()
    os.set_blocking(stdin_fd, False)
    sel.register(stdin_fd, selectors.EVENT_READ, data=("stdin", None))

    stdin_buf = bytearray()
    stdin_closed = False
    active = {}  # id -> _Invocation
    bg_procs = {}  # id -> _BgProcess

    def _close_bg_stdout(bg):
        if bg.proc.stdout is not None:
            try:
                sel.unregister(bg.proc.stdout)
            except (KeyError, ValueError):
                pass
            try:
                bg.proc.stdout.close()
            except OSError:
                pass
        bg.eof = True

    def _drain_bg_stdout(bg):
        if bg.eof or bg.proc.stdout is None:
            return
        while True:
            try:
                data = os.read(bg.proc.stdout.fileno(), CHUNK_SIZE)
            except (BlockingIOError, OSError):
                break
            if not data:
                _close_bg_stdout(bg)
                break
            bg.feed(data)

    def _finish_bg(bg, *, kill: bool = False):
        if bg.supervised:
            if kill:
                _drain_bg_stdout(bg)
                _close_bg_stdout(bg)
                ok, state = _finish_worker_bg(bg, kill=True)
                code = bg.proc.poll()
                if bg.exit_code is None:
                    raw_code = state.get("exit_code") if state is not None else code
                    if bg.timed_out:
                        bg.exit_code = 124
                    elif raw_code is not None:
                        bg.exit_code = raw_code
                    else:
                        bg.exit_code = 143 if bg.stopped else -9
                bg.cleanup_confirmed = ok
                return ok
            _drain_bg_stdout(bg)
            code = bg.proc.poll()
            if code is not None and bg.exit_code is None:
                _close_bg_stdout(bg)
                ok, state = _finish_worker_bg(bg, kill=False)
                raw_code = state.get("exit_code") if state is not None else code
                bg.exit_code = 124 if bg.timed_out else (raw_code if raw_code is not None else code)
                bg.cleanup_confirmed = ok
            return bg.cleanup_confirmed
        if kill:
            _drain_bg_stdout(bg)
            _close_bg_stdout(bg)
            ok = _kill_invocation(bg.proc)
            code = bg.proc.poll()
            if bg.exit_code is None:
                bg.exit_code = 124 if bg.timed_out else (code if code is not None else -9)
            bg.cleanup_confirmed = ok
            return ok
        _drain_bg_stdout(bg)
        code = bg.proc.poll()
        if code is not None and bg.exit_code is None:
            _close_bg_stdout(bg)
            bg.exit_code = code
            bg.cleanup_confirmed = _kill_invocation(bg.proc)
        return bg.cleanup_confirmed

    def finish(inv):
        if inv.proc.stdout is not None:
            try:
                sel.unregister(inv.proc.stdout)
            except (KeyError, ValueError):
                pass
            try:
                inv.proc.stdout.close()
            except OSError:
                pass
        cleanup_ok = _finish_worker(inv) if worker else _kill_invocation(inv.proc)
        code = inv.proc.poll()
        exit_code = 124 if inv.timed_out else 143 if inv.cancelled else (code if code is not None and code >= 0 else 1)
        if not worker:
            _save_state(inv.control, {
                "pid": inv.proc.pid, "phase": "done", "exit_code": exit_code,
                "timed_out": inv.timed_out, "cancelled": inv.cancelled,
            })
        active.pop(inv.id, None)
        _write_json({
            "id": inv.id, "type": "done", "exit_code": exit_code,
            "timed_out": inv.timed_out, "cancelled": inv.cancelled,
            "cleanup_confirmed": cleanup_ok,
        })

    def handle_request(msg):
        op = msg.get("op")
        if op == "ping":
            _write_json({"type": "pong", "daemon_id": daemon_id})
            return True
        if op == "shutdown":
            return False
        if op == "cancel":
            inv = active.get(msg.get("id"))
            if inv is not None:
                inv.cancelled = True
                finish(inv)
            return True
        if op == "run":
            inv_id = msg["id"]
            cwd = msg["cwd"]
            env = msg.get("env")
            control = msg.get("control")
            timeout = float(msg.get("timeout", 600.0))
            argv = msg["argv"]
            if worker:
                argv = [sys.executable, "-I", "-c", worker, "run", control, str(timeout), *argv]
            if control:
                Path(control).mkdir(parents=True, mode=0o700, exist_ok=True)
            if env and env.get("HOME"):
                Path(env["HOME"]).mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                proc = subprocess.Popen(
                    argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as error:
                _write_json({
                    "id": inv_id, "type": "error",
                    "error": f"{type(error).__name__}: {error}",
                    "cleanup_confirmed": True,
                })
                return True
            if not worker:
                _save_state(control, {"pid": proc.pid, "phase": "running"})
            os.set_blocking(proc.stdout.fileno(), False)
            inv = _Invocation(inv_id, proc, control, time.monotonic() + timeout)
            active[inv_id] = inv
            sel.register(proc.stdout, selectors.EVENT_READ, data=("stdout", inv))
            return True
        if op == "start_bg":
            req_id = msg.get("req_id")
            proc_id = msg["id"]
            run_id = str(msg["run_id"])
            cwd = msg["cwd"]
            env = msg.get("env")
            timeout = float(msg.get("timeout", 600.0))
            window = int(msg.get("max_output_bytes", 1_048_576))
            argv = msg["argv"]
            control = msg.get("control")
            supervised = bool(worker)
            if env and env.get("HOME"):
                Path(env["HOME"]).mkdir(parents=True, mode=0o700, exist_ok=True)
            if env and env.get("TMPDIR"):
                Path(env["TMPDIR"]).mkdir(parents=True, mode=0o700, exist_ok=True)
            spawn_argv = argv
            if supervised:
                if not control:
                    base_tmp = (env or {}).get("TMPDIR") or "/tmp"
                    control = str(Path(base_tmp) / f".chagent-bg-{proc_id}")
                Path(control).mkdir(parents=True, mode=0o700, exist_ok=True)
                spawn_argv = [sys.executable, "-I", "-c", worker, "run", control, str(timeout), *argv]
            try:
                proc = subprocess.Popen(
                    spawn_argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as error:
                _write_json({
                    "req_id": req_id, "type": "bg_error",
                    "error": f"{type(error).__name__}: {error}",
                })
                return True
            os.set_blocking(proc.stdout.fileno(), False)
            bg = _BgProcess(
                proc_id, run_id, proc, time.monotonic() + timeout, window,
                control=control, supervised=supervised,
            )
            bg_procs[proc_id] = bg
            sel.register(proc.stdout, selectors.EVENT_READ, data=("bg_stdout", bg))
            _write_json({
                "req_id": req_id, "type": "bg_started",
                "id": proc_id, "pid": proc.pid, "daemon_id": daemon_id,
            })
            return True
        if op == "read_bg":
            req_id = msg.get("req_id")
            proc_id = msg.get("id")
            run_id = str(msg.get("run_id", ""))
            bg = bg_procs.get(proc_id)
            if bg is None or bg.run_id != run_id:
                _write_json({"req_id": req_id, "type": "bg_error", "error": "unknown_process"})
                return True
            _drain_bg_stdout(bg)
            if bg.exit_code is None and bg.proc.poll() is not None:
                _finish_bg(bg, kill=False)
            since = int(msg.get("since", 0))
            max_bytes = int(msg.get("max_bytes", 65536))
            chunk, next_cursor, missed = bg.read_since(since, max_bytes=max_bytes)
            _write_json({
                "req_id": req_id, "type": "bg_read", "id": proc_id,
                "running": bg.exit_code is None,
                "exit_code": bg.exit_code,
                "timed_out": bg.timed_out,
                "stopped": bg.stopped,
                "cursor": bg.cursor,
                "window_start": bg.window_start,
                "dropped": bg.dropped,
                "next_cursor": next_cursor,
                "missed": missed,
                "data": base64.b64encode(chunk).decode("ascii"),
            })
            return True
        if op == "stop_bg":
            req_id = msg.get("req_id")
            proc_id = msg.get("id")
            run_id = str(msg.get("run_id", ""))
            bg = bg_procs.get(proc_id)
            if bg is None or bg.run_id != run_id:
                _write_json({"req_id": req_id, "type": "bg_error", "error": "unknown_process"})
                return True
            if bg.exit_code is None:
                bg.stopped = True
                ok = _finish_bg(bg, kill=True)
            else:
                ok = bg.cleanup_confirmed
            _write_json({
                "req_id": req_id, "type": "bg_stopped", "id": proc_id,
                "exit_code": bg.exit_code, "cleanup_confirmed": ok,
                "cursor": bg.cursor,
            })
            return True
        if op == "list_bg":
            req_id = msg.get("req_id")
            run_id = str(msg.get("run_id", ""))
            items = []
            for bg in list(bg_procs.values()):
                if bg.run_id != run_id:
                    continue
                _drain_bg_stdout(bg)
                if bg.exit_code is None and bg.proc.poll() is not None:
                    _finish_bg(bg, kill=False)
                items.append({
                    "id": bg.id,
                    "running": bg.exit_code is None,
                    "exit_code": bg.exit_code,
                    "timed_out": bg.timed_out,
                    "stopped": bg.stopped,
                    "cursor": bg.cursor,
                    "window_start": bg.window_start,
                    "dropped": bg.dropped,
                })
            _write_json({
                "req_id": req_id, "type": "bg_list",
                "run_id": run_id, "processes": items,
            })
            return True
        if op == "stop_run_bg":
            req_id = msg.get("req_id")
            run_id = str(msg.get("run_id", ""))
            owned = [bg for bg in list(bg_procs.values()) if bg.run_id == run_id]
            # Signal all live supervised workers concurrently first so multi-process runs
            # clean up in parallel instead of paying sequential wait latencies.
            for bg in owned:
                if bg.exit_code is None and bg.supervised:
                    bg.stopped = True
                    _drain_bg_stdout(bg)
                    _close_bg_stdout(bg)
                    _signal_worker_stop(bg.control, bg.proc)
            all_ok = True
            for bg in owned:
                if bg.exit_code is None:
                    bg.stopped = True
                    ok = _finish_bg(bg, kill=True)
                else:
                    ok = bg.cleanup_confirmed
                all_ok = all_ok and ok
                bg_procs.pop(bg.id, None)
            _write_json({
                "req_id": req_id, "type": "bg_run_stopped",
                "run_id": run_id, "stopped": len(owned),
                "cleanup_confirmed": all_ok, "daemon_id": daemon_id,
            })
            return True
        return True

    running = True
    try:
        while running and (not stdin_closed or active):
            now = time.monotonic()
            has_live_bg = any(bg.exit_code is None for bg in bg_procs.values())
            wait = 0.05 if (active or has_live_bg) else 1.0
            for inv in list(active.values()):
                rem = inv.deadline - now
                if rem <= 0:
                    inv.timed_out = True
                    finish(inv)
                elif rem < wait:
                    wait = rem
            for bg in list(bg_procs.values()):
                if bg.exit_code is not None:
                    continue
                rem = bg.deadline - now
                if rem <= 0:
                    bg.timed_out = True
                    _finish_bg(bg, kill=True)
                elif rem < wait:
                    wait = rem
            if not active and stdin_closed:
                break
            events = sel.select(timeout=max(0.005, wait))
            for key, _ in events:
                kind, target = key.data
                if kind == "stdin":
                    try:
                        chunk = os.read(stdin_fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        stdin_closed = True
                        try:
                            sel.unregister(stdin_fd)
                        except (KeyError, ValueError):
                            pass
                        continue
                    stdin_buf.extend(chunk)
                    while (nl := stdin_buf.find(b"\n")) != -1:
                        raw = bytes(stdin_buf[:nl])
                        del stdin_buf[:nl + 1]
                        if not raw.strip():
                            continue
                        try:
                            msg = json.loads(raw.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            continue
                        if not handle_request(msg):
                            running = False
                            break
                elif kind == "stdout" and target.id in active:
                    inv = target
                    try:
                        data = os.read(inv.proc.stdout.fileno(), CHUNK_SIZE)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if data:
                        _write_json({
                            "id": inv.id, "type": "output",
                            "data": base64.b64encode(data).decode("ascii"),
                        })
                    else:
                        # EOF can precede process exit. Preserve the real status even
                        # when the child closes its output early and keeps running.
                        inv.eof = True
                        sel.unregister(inv.proc.stdout)
                elif kind == "bg_stdout" and target.id in bg_procs:
                    bg = target
                    try:
                        data = os.read(bg.proc.stdout.fileno(), CHUNK_SIZE)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if data:
                        bg.feed(data)
                    else:
                        _close_bg_stdout(bg)
            for inv in list(active.values()):
                if inv.proc.poll() is not None:
                    if inv.eof:
                        finish(inv)
                        continue
                    # Drain any remaining buffered bytes before closing.
                    while True:
                        try:
                            data = os.read(inv.proc.stdout.fileno(), CHUNK_SIZE)
                        except (BlockingIOError, OSError):
                            break
                        if not data:
                            inv.eof = True
                            break
                        _write_json({
                            "id": inv.id, "type": "output",
                            "data": base64.b64encode(data).decode("ascii"),
                        })
                    if inv.eof:
                        finish(inv)
            for bg in list(bg_procs.values()):
                if bg.exit_code is None and bg.proc.poll() is not None:
                    _finish_bg(bg, kill=False)
    finally:
        for inv in list(active.values()):
            inv.cancelled = True
            finish(inv)
        for bg in list(bg_procs.values()):
            if bg.exit_code is None:
                bg.stopped = True
                _finish_bg(bg, kill=True)
            else:
                _close_bg_stdout(bg)
        bg_procs.clear()
        sel.close()


if __name__ == "__main__":
    main()
