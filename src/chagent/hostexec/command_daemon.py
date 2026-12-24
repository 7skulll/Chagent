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


def _finish_worker(inv):
    # The invocation supervisor owns its descendants and its state file.
    # Never waitpid(-1) here: that could consume a sibling's exit status.
    try:
        if inv.timed_out or inv.cancelled:
            inv.proc.terminate()
        inv.proc.wait(timeout=5)
        state = json.loads((Path(inv.control) / "state.json").read_text())
        if state.get("pid") != inv.proc.pid or state.get("phase") != "done":
            return False
        inv.timed_out |= bool(state.get("timed_out"))
        return True
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def main():
    worker = sys.argv[1] if len(sys.argv) > 1 else None
    if not worker:
        _enable_subreaper()
    sel = selectors.DefaultSelector()
    stdin_fd = sys.stdin.fileno()
    os.set_blocking(stdin_fd, False)
    sel.register(stdin_fd, selectors.EVENT_READ, data=("stdin", None))

    stdin_buf = bytearray()
    stdin_closed = False
    active = {}  # id -> _Invocation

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
            _write_json({"type": "pong"})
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
        return True

    running = True
    try:
        while running and (not stdin_closed or active):
            now = time.monotonic()
            wait = 0.05 if active else 1.0
            for inv in list(active.values()):
                rem = inv.deadline - now
                if rem <= 0:
                    inv.timed_out = True
                    finish(inv)
                elif rem < wait:
                    wait = rem
            if not active and stdin_closed:
                break
            events = sel.select(timeout=max(0.005, wait))
            for key, _ in events:
                kind, inv = key.data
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
                elif kind == "stdout" and inv.id in active:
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
    finally:
        for inv in list(active.values()):
            inv.cancelled = True
            finish(inv)
        sel.close()


if __name__ == "__main__":
    main()
