"""Execution boundary description for a process already placed in a container.

The filesystem and shell tools keep this interface so their run lifecycle does
not depend on a particular deployment. No in-process kernel sandbox is applied.
"""

from dataclasses import dataclass
from contextlib import asynccontextmanager
from enum import Enum
from hashlib import sha256
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import sys
from time import monotonic
from typing import Sequence
from uuid import UUID, uuid4

from chagent.tools.container_policy import ContainerPolicy

from chagent.boundaries import validate_workspace

_COMMAND_WORKER_SOURCE: str | None = None


def _command_worker_source() -> str:
    global _COMMAND_WORKER_SOURCE
    if _COMMAND_WORKER_SOURCE is None:
        from chagent.hostexec import command_worker
        _COMMAND_WORKER_SOURCE = Path(command_worker.__file__).read_text()
    return _COMMAND_WORKER_SOURCE


@dataclass(frozen=True, slots=True)
class SandboxSettings:
    mode: str = "off"
    network: bool = True
    writable_workspace: bool = True
    containerized: bool = False
    host_controller: bool = False
    max_processes: int = 4
    process_timeout: float = 600.0

    def __post_init__(self) -> None:
        if self.mode != "off":
            raise ValueError("In-process sandbox profiles have been removed; run Chagent in a container")
        if not isinstance(self.writable_workspace, bool):
            raise ValueError("writable_workspace must be boolean")

    @property
    def allows_execution(self) -> bool:
        """The runtime half of ``boundary=container`` + ``capability=full``.

        One predicate, so the tool assembly, the web entry and the runner
        cannot each spell out a slightly different subset of these three flags.
        """
        return self.containerized and self.mode == "off" and self.writable_workspace


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    workspace: Path
    network: bool = True
    writable_workspace: bool = True
    containerized: bool = False


@dataclass(frozen=True, slots=True)
class SandboxSupport:
    available: bool
    backend: str
    checks: dict[str, bool]
    detail: str = ""


class ContainerCleanupPending(RuntimeError):
    """Execution may have effects beyond the end of the tool call."""


class ContainerPresence(Enum):
    """Conservative classification of a ``docker inspect`` probe."""

    EXISTS = "exists"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ContainerInspectResult:
    presence: ContainerPresence
    details: dict | None = None
    raw: str = ""
    error: str = ""


_DOCKER_TRANSPORT_OR_DAEMON_ERROR_MARKERS = (
    "cannot connect",
    "failed to connect",
    "is the docker daemon running",
    "permission denied",
    "dial unix",
    "dial tcp",
    "timed out",
    "context deadline exceeded",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "connection refused",
    "connection reset",
    "broken pipe",
    "unexpected eof",
    "docker cli is unavailable",
)

_DOCKER_ABSENT_PATTERN = re.compile(r"\bno such (?:object|container)(?::\s*([^\s]+))?", re.IGNORECASE)


def _is_confirmed_container_absent(output: str, name: str) -> bool:
    """Return True only when Docker explicitly reports the target container does not exist."""
    text = (output or "").strip()
    if not text:
        return False
    lower = text.lower()
    if any(marker in lower for marker in _DOCKER_TRANSPORT_OR_DAEMON_ERROR_MARKERS):
        return False
    match = _DOCKER_ABSENT_PATTERN.search(text)
    if match is None:
        return False
    target = match.group(1)
    if target:
        cleaned = target.strip("\"'.,;:")
        if cleaned and cleaned.lower() != name.lower():
            return False
    return True


class Sandbox:
    """Keep the tool wrapper API while execution is provided by deployment."""

    def __init__(self, settings: SandboxSettings):
        self.settings = settings
        self.enabled = settings.containerized
        self._locks: dict[str, asyncio.Lock] = {}
        self._lease_locks: dict[str, asyncio.Lock] = {}
        self._site_uses: dict[str, int] = {}
        self._run_containers: dict[str, str] = {}
        self.container_policy = ContainerPolicy()
        self._environments: dict[str, dict] = {}
        self._cleanup_pending: set[str] = set()
        self._verified_runs: dict[str, tuple[str, Path]] = {}
        self._image_id_cache: dict[str, tuple[float, str]] = {}
        self._repo_digests_cache: dict[str, list | None] = {}
        self._daemons: dict[str, object] = {}
        self._container_epochs: dict[str, int] = {}
        self._bg_runs: dict[str, tuple[str, int, dict[str, dict]]] = {}
        self._bg_attempted: dict[str, tuple[str, int, set[str]]] = {}
        self.use_daemon: bool = True
        self.bg_max_per_run: int = settings.max_processes
        self.bg_wall_timeout: float = settings.process_timeout
        self.image_cache_ttl: float = 30.0
        self.database = None
        self.owner_guard = None

    @property
    def supports_daemon(self) -> bool:
        return self.use_daemon and type(self) is Sandbox and self.settings.host_controller

    @property
    def supports_bg_processes(self) -> bool:
        raw = os.environ.get("CHAGENT_CONTAINER_BG_PROCESSES", "true").strip().lower()
        return self.supports_daemon and raw not in {"0", "false", "off", "no"}

    def _clear_container_bg_state(self, name: str, *, before_epoch: int) -> None:
        """Purge background-process bookkeeping belonging to a replaced/reaped container epoch."""
        for owner_key, entry in list(self._bg_runs.items()):
            if entry[0] == name and entry[1] < before_epoch:
                self._bg_runs.pop(owner_key, None)
        for owner_key, entry in list(self._bg_attempted.items()):
            if entry[0] == name and entry[1] < before_epoch:
                self._bg_attempted.pop(owner_key, None)

    async def _close_daemon(self, name: str) -> None:
        client = self._daemons.pop(name, None)
        if client is not None:
            await client.close()

    def _lease_lock(self, name: str) -> asyncio.Lock:
        return self._lease_locks.setdefault(name, asyncio.Lock())

    @asynccontextmanager
    async def use(self, workspace: Path):
        """Keep GC away from a site operation, including its startup window."""
        if self.owner_guard is not None:
            self.owner_guard(Path(workspace))
        name = self.container_name(workspace)
        async with self._lease_lock(name):
            self._site_uses[name] = self._site_uses.get(name, 0) + 1
        try:
            yield
        finally:
            async with self._lease_lock(name):
                remaining = self._site_uses[name] - 1
                if remaining:
                    self._site_uses[name] = remaining
                else:
                    self._site_uses.pop(name, None)

    async def _touch_container(self, root: Path, name: str, image_id: str, *, stale: bool | None = None) -> None:
        if self.database is None:
            return
        if stale is None:
            stale = await self.image_stale(image_id)
        state = "stale_image" if stale else "ready"
        async with self.database.connection() as connection:
            await connection.execute(
                "INSERT INTO workspace_containers (workspace_id,container_name,image_id,state,last_used_at) "
                "SELECT w.id,%s,%s,%s,now() FROM workspaces w "
                "JOIN workspace_bindings b ON b.workspace_id=w.id AND b.state='active' "
                "WHERE w.root_path=%s ON CONFLICT (workspace_id) DO UPDATE SET "
                "container_name=EXCLUDED.container_name,image_id=EXCLUDED.image_id,"
                "state=EXCLUDED.state,last_used_at=now()",
                (name, image_id, state, str(root)))

    async def image_stale(self, container_image_id: str) -> bool:
        image = os.environ.get("CHAGENT_EXECUTOR_IMAGE", "chagent:local")
        now = monotonic()
        cached = self._image_id_cache.get(image)
        if cached is not None and now - cached[0] < self.image_cache_ttl:
            return cached[1] != container_image_id
        code, current = await self._docker("image", "inspect", image, "--format", "{{.Id}}")
        if code:
            self._image_id_cache.pop(image, None)
            raise RuntimeError("Configured executor image is unavailable")
        current_id = current.strip()
        self._image_id_cache[image] = (now, current_id)
        return current_id != container_image_id

    async def _inspect_container(self, name: str, *, parse_json: bool = True) -> ContainerInspectResult:
        """Inspect a container and classify presence conservatively as EXISTS, ABSENT, or UNKNOWN."""
        fmt = "{{json .}}" if parse_json else "{{.Id}}"
        try:
            code, raw = await self._docker("inspect", name, "--format", fmt)
        except (RuntimeError, OSError, TimeoutError) as error:
            return ContainerInspectResult(ContainerPresence.UNKNOWN, error=str(error))
        if code == 0:
            if not parse_json:
                text = raw.strip()
                if text:
                    return ContainerInspectResult(ContainerPresence.EXISTS, raw=text)
                return ContainerInspectResult(ContainerPresence.UNKNOWN, raw=raw,
                                              error="Empty docker inspect output")
            try:
                details = json.loads(raw)
            except ValueError as error:
                return ContainerInspectResult(ContainerPresence.UNKNOWN, raw=raw,
                                              error=f"Malformed docker inspect output: {error}")
            if not isinstance(details, dict):
                return ContainerInspectResult(ContainerPresence.UNKNOWN, raw=raw,
                                              error="Unexpected docker inspect payload")
            return ContainerInspectResult(ContainerPresence.EXISTS, details=details, raw=raw)
        if _is_confirmed_container_absent(raw, name):
            return ContainerInspectResult(ContainerPresence.ABSENT, raw=raw, error=raw.strip()[-200:])
        detail = raw.strip()[-200:] or f"docker inspect exited with status {code}"
        return ContainerInspectResult(ContainerPresence.UNKNOWN, raw=raw, error=detail)

    async def container_detail(self, workspace: Path) -> dict:
        root = validate_workspace(Path(workspace))
        if self.owner_guard is not None:
            self.owner_guard(root)
        name = self.container_name(root)
        inspected = await self._inspect_container(name)
        if inspected.presence is ContainerPresence.ABSENT:
            return {"container_name": name, "state": "missing", "image_stale": False,
                    "image_id": None, "running": False}
        if inspected.presence is ContainerPresence.UNKNOWN:
            raise RuntimeError(f"Could not inspect workspace container: {inspected.error}")
        details = inspected.details
        assert details is not None
        image_id = details.get("Image", "")
        return {"container_name": name,
                "state": "running" if details.get("State", {}).get("Running") else "stopped",
                "image_stale": await self.image_stale(image_id), "image_id": image_id,
                "running": bool(details.get("State", {}).get("Running")),
                "started_at": details.get("State", {}).get("StartedAt")}

    async def rebuild_container(self, workspace: Path, workspace_id, database) -> str:
        """Explicit replacement; refuse all active work and retain the cache volume."""
        root = validate_workspace(Path(workspace))
        if self.owner_guard is not None:
            self.owner_guard(root)
        name = self.container_name(root)
        old_container_id: str | None = None
        async with self._lease_lock(name):
            if self._site_uses.get(name) or name in self._run_containers.values():
                raise RuntimeError("Workspace container is in use")
            async with self._locks.setdefault(name, asyncio.Lock()):
                async with database.connection() as connection:
                    cursor = await connection.execute(
                        "SELECT EXISTS (SELECT 1 FROM runs r JOIN sessions s ON s.id=r.session_id "
                        "WHERE s.workspace_id=%s AND r.status IN ('queued','running')) AS active_run, "
                        "EXISTS (SELECT 1 FROM workspace_services "
                        "WHERE workspace_id=%s AND status IN ('starting','running')) AS active_site",
                        (workspace_id, workspace_id))
                    guard = await cursor.fetchone()
                if guard["active_run"] or guard["active_site"]:
                    raise RuntimeError("Stop the active run or website before rebuilding")
                image = os.environ.get("CHAGENT_EXECUTOR_IMAGE", "chagent:local")
                image_code, _ = await self._docker("image", "inspect", image, "--format", "{{.Id}}")
                if image_code:
                    raise RuntimeError("Configured executor image is unavailable")
                inspected = await self._inspect_container(name)
                if inspected.presence is ContainerPresence.UNKNOWN:
                    raise RuntimeError(f"Could not inspect workspace container before rebuild: {inspected.error}")
                if inspected.presence is ContainerPresence.EXISTS:
                    details = inspected.details
                    assert details is not None
                    old_container_id = details.get("Id") or None
                    expected_hash = sha256(os.fsencode(root)).hexdigest()
                    mounts = details.get("Mounts") or []
                    if (details.get("Config", {}).get("Labels", {}).get("chagent.workspace") != expected_hash
                            or not any(m.get("Type") == "bind" and m.get("Source") == str(root)
                                       and m.get("Destination") == str(root) for m in mounts)):
                        raise RuntimeError("Container identity does not match this workspace")
                    if details.get("State", {}).get("Running") and await self._site_worker_running(name):
                        raise RuntimeError("Stop the website before rebuilding")
                    await self._remove_container(name, "Could not remove old workspace container: ")
                new_epoch = self._container_epochs.get(name, 0) + 1
                self._container_epochs[name] = new_epoch
                self._cleanup_pending.discard(name)
                self._clear_container_bg_state(name, before_epoch=new_epoch)
                self._image_id_cache.clear()
                self._invalidate_verified(name)
                async with database.connection() as connection:
                    await connection.execute(
                        "UPDATE container_invocations SET cleanup_confirmed=true WHERE container_name=%s", (name,))
                    await connection.execute("UPDATE workspace_containers SET state='reaped',cleanup_pending=false WHERE workspace_id=%s",
                                             (workspace_id,))
        rebuilt = await self.ensure_container(root)
        if old_container_id is not None:
            new_container_id = (self._environments.get(rebuilt) or {}).get("container_id")
            if new_container_id == old_container_id:
                raise RuntimeError("Rebuilt workspace container unexpectedly reused the previous container ID")
        return rebuilt

    @classmethod
    def from_settings(cls, settings) -> "Sandbox":
        return cls(SandboxSettings(
            mode=settings.sandbox,
            network=settings.sandbox_network,
            writable_workspace=settings.sandbox_writable,
            containerized=settings.axes.boundary == "container",
            host_controller=settings.execution_profile == "host-controller",
            max_processes=getattr(settings, "max_processes", 4),
            process_timeout=getattr(settings, "process_timeout", 600.0),
        ))

    def policy(self, workspace: Path, *, owner=None) -> SandboxPolicy:
        return SandboxPolicy(validate_workspace(Path(workspace)), self.settings.network,
                             self.settings.writable_workspace, self.settings.containerized)

    def environment(self, workspace: Path, *, owner=None) -> dict[str, str] | None:
        if self.settings.host_controller:
            return {**{key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ},
                    "TMPDIR": f"/tmp/chagent-run-{owner}" if owner is not None else "/tmp"}
        if self.settings.containerized:
            # Commands need toolchains, never the agent's API keys or DB URL.
            return {"PATH": "/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
                    "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
        return None

    def record(self, policy: SandboxPolicy) -> dict:
        return {"boundary": "container" if policy.containerized else "none",
                "network": policy.network, "workspace_writable": policy.writable_workspace,
                "image": os.environ.get("CHAGENT_EXECUTOR_IMAGE", "chagent:local") if policy.containerized else None,
                **({"backend": "docker-per-workspace"} if self.settings.host_controller else {})}

    @staticmethod
    def container_name(workspace: Path) -> str:
        root = validate_workspace(Path(workspace))
        return "chagent-ws-" + sha256(os.fsencode(root)).hexdigest()[:20]

    @staticmethod
    async def _docker(*args: str, timeout: float = 20) -> tuple[int, str]:
        if shutil.which("docker") is None:
            raise RuntimeError("Docker CLI is unavailable")
        child = await asyncio.create_subprocess_exec("docker", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            output, _ = await asyncio.wait_for(child.communicate(), timeout)
        except TimeoutError:
            child.kill()
            await child.communicate()
            raise RuntimeError("Docker operation timed out") from None
        return child.returncode, output.decode(errors="replace")

    async def ensure_container(self, workspace: Path, *, allow_cleanup_pending: bool = False) -> str:
        if not self.settings.host_controller:
            raise RuntimeError("Per-workspace containers require host-controller mode")
        root = validate_workspace(Path(workspace))
        if self.owner_guard is not None:
            self.owner_guard(root)
        name = self.container_name(root)
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            if name in self._cleanup_pending and not allow_cleanup_pending:
                raise RuntimeError("Container cleanup_pending; explicitly rebuild after stopping active work")
            if self.database is not None:
                async with self.database.connection() as connection:
                    cursor = await connection.execute(
                        "SELECT cleanup_pending FROM workspace_containers WHERE container_name=%s", (name,))
                    row = await cursor.fetchone()
                    if row and row['cleanup_pending'] and not allow_cleanup_pending:
                        raise RuntimeError("Container cleanup_pending; explicitly rebuild after stopping active work")
                    cursor = await connection.execute(
                        "SELECT i.invocation FROM container_invocations i JOIN runs r ON r.id=i.run_id "
                        "WHERE i.container_name=%s AND NOT i.cleanup_confirmed "
                        "AND r.status NOT IN ('queued','running') LIMIT 1", (name,))
                    if await cursor.fetchone() and not allow_cleanup_pending:
                        raise RuntimeError("Container cleanup_pending; unfinished invocation from a terminal run")
            inspected = await self._inspect_container(name)
            if inspected.presence is ContainerPresence.UNKNOWN:
                raise RuntimeError(f"Could not inspect workspace container: {inspected.error}")
            if inspected.presence is ContainerPresence.EXISTS:
                details = inspected.details
                assert details is not None
                differences = self.container_policy.differences(details, root,
                    os.environ.get("CHAGENT_EXECUTOR_IMAGE", "chagent:local"))
                if differences:
                    raise RuntimeError("Existing workspace container does not match the required isolation policy: "
                                       + ", ".join(differences) + "; explicitly rebuild after stopping active work")
                if name in self._cleanup_pending and not allow_cleanup_pending:
                    raise RuntimeError("Container cleanup_pending; explicitly rebuild after stopping active work")
                await self._remember_environment(name, root, details)
                if not details.get("State", {}).get("Running"):
                    code, message = await self._docker("start", name)
                    if code:
                        raise RuntimeError("Could not restart workspace container: " + message[-400:])
                await self._touch_container(root, name, details.get("Image", ""),
                                            stale=self._environments[name]["image_stale"])
                return name
            if allow_cleanup_pending:
                raise RuntimeError("Workspace container is absent; no service to stop")
            image = os.environ.get("CHAGENT_EXECUTOR_IMAGE", "chagent:local")
            code, message = await self._docker("run", "-d", "--name", name,
                *self.container_policy.create_args(root, image), timeout=60)
            if code:
                raise RuntimeError("Could not create workspace container: " + message[-400:])
            created = await self._inspect_container(name)
            if created.presence is not ContainerPresence.EXISTS or created.details is None:
                raise RuntimeError(f"Could not inspect new workspace container: {created.error}")
            details = created.details
            differences = self.container_policy.differences(details, root, image)
            if differences:
                raise RuntimeError("New workspace container violates policy: " + ", ".join(differences))
            await self._remember_environment(name, root, details)
            await self._touch_container(root, name, details["Image"],
                                        stale=self._environments[name]["image_stale"])
            return name

    def _invalidate_verified(self, container_name: str) -> None:
        stale_owners = [owner for owner, (cname, _) in self._verified_runs.items() if cname == container_name]
        for owner in stale_owners:
            self._verified_runs.pop(owner, None)

    async def wrap(self, argv: Sequence[str], workspace: Path, *, owner=None,
                   workdir: Path | None = None, timeout_seconds: float | None = None) -> tuple[list[str], dict]:
        policy = self.policy(workspace, owner=owner)
        if not policy.containerized:
            raise PermissionError("Command execution requires the container boundary")
        if self.settings.host_controller:
            if owner is None:
                raise ValueError("Container command requires a run owner")
            owner_key = str(owner)
            name = self.container_name(policy.workspace)
            verified = self._verified_runs.get(owner_key)
            if (verified == (name, policy.workspace) and name not in self._cleanup_pending
                    and name in self._environments):
                pass
            else:
                async with self._lease_lock(name):
                    self._run_containers[owner_key] = name
                try:
                    name = await self.ensure_container(policy.workspace)
                    async with self._lease_lock(name):
                        self._run_containers[owner_key] = name
                    self._verified_runs[owner_key] = (name, policy.workspace)
                except BaseException:
                    async with self._lease_lock(name):
                        self._run_containers.pop(owner_key, None)
                    self._verified_runs.pop(owner_key, None)
                    raise
            scratch = f"/tmp/chagent-run-{owner}"
            cwd = validate_workspace(workdir or policy.workspace)
            if cwd != policy.workspace and not cwd.is_relative_to(policy.workspace):
                raise PermissionError("Command directory is outside workspace")
            invocation = uuid4().hex
            control = f"{scratch}/calls/{invocation}"
            source = _command_worker_source()
            if self.database is not None:
                async with self.database.connection() as connection:
                    await connection.execute(
                        "INSERT INTO container_invocations (invocation,container_name,run_id,control_path,environment) "
                        "VALUES (%s,%s,%s,%s,%s::jsonb)",
                        (UUID(invocation), name, owner, control, json.dumps(self._environments[name])))
            return (["docker", "exec", "--workdir", str(cwd),
                     "--env", "PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
                     "--env", "HOME=" + scratch, "--env", "TMPDIR=" + scratch,
                     "--env", "PYTHONPATH=" + str(policy.workspace),
                     name, "/app/.venv/bin/python", "-I", "-c", source,
                     "run", control, str(timeout_seconds or 600), *argv],
                    {**self.record(policy), "container": name, "invocation": invocation,
                     "control_path": control, "environment": self._environments.get(name)})
        return list(argv), self.record(policy)

    async def _remember_environment(self, name, root, details):
        manifest = self.container_policy.manifest(details, root)
        if not manifest['container_id'] or not manifest['image_id']:
            raise RuntimeError("Container environment identity unavailable")
        image_id = details['Image']
        if image_id in self._repo_digests_cache:
            manifest['repo_digests'] = self._repo_digests_cache[image_id]
        else:
            code, raw = await self._docker("image", "inspect", image_id, "--format", "{{json .RepoDigests}}")
            digests = json.loads(raw) if code == 0 and raw.strip() else None
            self._repo_digests_cache[image_id] = digests
            manifest['repo_digests'] = digests
        manifest['image_stale'] = await self.image_stale(image_id)
        self._environments[name] = manifest

    async def finish_invocation(self, record, *, clean_exit: bool = False):
        if not self.settings.host_controller or not record.get('invocation'):
            return
        name = record['container']
        if not clean_exit:
            source = _command_worker_source()
            try:
                code, output = await self._docker('exec', name, '/app/.venv/bin/python', '-I', '-c', source,
                                                  'stop', record['control_path'], timeout=12)
                if code:
                    raise RuntimeError(output[-300:])
            except (OSError, RuntimeError):
                record['cleanup_confirmed'] = False
                self._cleanup_pending.add(name)
                self._invalidate_verified(name)
                if self.database is not None:
                    async with self.database.connection() as connection:
                        await connection.execute(
                            "UPDATE workspace_containers SET cleanup_pending=true WHERE container_name=%s", (name,))
                raise ContainerCleanupPending('Container cleanup_pending; invocation exit could not be confirmed') from None
        if self.database is not None:
            async with self.database.connection() as connection:
                await connection.execute(
                    "UPDATE container_invocations SET cleanup_confirmed=true WHERE invocation=%s AND container_name=%s",
                    (UUID(record['invocation']), name))
        record['cleanup_confirmed'] = True

    async def run_in_daemon(
        self,
        argv: Sequence[str],
        workspace: Path,
        *,
        owner,
        workdir: Path | None = None,
        timeout_seconds: float | None = None,
        on_chunk,
        signal: asyncio.Event | None = None,
    ):
        """Run a one-shot command through the container's persistent daemon.

        Returns ``(DaemonExecResult, sandbox_record)`` on success, or ``None``
        if the daemon could not be started before execution (caller should fall
        back to ``wrap``). Never returns ``None`` after a command has started.
        """
        from chagent.hostexec.daemon_client import ContainerDaemonClient, DaemonUnavailableError

        policy = self.policy(workspace, owner=owner)
        if not policy.containerized:
            raise PermissionError("Command execution requires the container boundary")
        if owner is None:
            raise ValueError("Container command requires a run owner")
        owner_key = str(owner)
        name = self.container_name(policy.workspace)
        verified = self._verified_runs.get(owner_key)
        if not (verified == (name, policy.workspace) and name not in self._cleanup_pending
                and name in self._environments):
            async with self._lease_lock(name):
                self._run_containers[owner_key] = name
            try:
                name = await self.ensure_container(policy.workspace)
                async with self._lease_lock(name):
                    self._run_containers[owner_key] = name
                self._verified_runs[owner_key] = (name, policy.workspace)
            except BaseException:
                async with self._lease_lock(name):
                    self._run_containers.pop(owner_key, None)
                self._verified_runs.pop(owner_key, None)
                raise
        cwd = validate_workspace(workdir or policy.workspace)
        if cwd != policy.workspace and not cwd.is_relative_to(policy.workspace):
            raise PermissionError("Command directory is outside workspace")
        client = self._daemons.get(name)
        if client is None:
            client = ContainerDaemonClient.for_container(name)
            self._daemons[name] = client
        try:
            await client.ensure_started()
        except DaemonUnavailableError:
            await self._close_daemon(name)
            return None

        scratch = f"/tmp/chagent-run-{owner}"
        invocation = uuid4().hex
        control = f"{scratch}/calls/{invocation}"
        sandbox_record = {
            **self.record(policy), "container": name, "invocation": invocation,
            "control_path": control, "environment": self._environments.get(name),
        }
        if self.database is not None:
            async with self.database.connection() as connection:
                await connection.execute(
                    "INSERT INTO container_invocations (invocation,container_name,run_id,control_path,environment) "
                    "VALUES (%s,%s,%s,%s,%s::jsonb)",
                    (UUID(invocation), name, owner, control, json.dumps(self._environments[name])))
        env = {
            "PATH": "/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": scratch,
            "TMPDIR": scratch,
            "PYTHONPATH": str(policy.workspace),
            "LANG": "C.UTF-8",
        }
        try:
            result = await client.run(
                invocation=invocation,
                argv=argv,
                cwd=str(cwd),
                env=env,
                control=control,
                timeout_seconds=float(timeout_seconds or 600),
                on_chunk=on_chunk,
                signal=signal,
            )
        except BaseException:
            if isinstance(sys.exc_info()[1], DaemonUnavailableError):
                await self._close_daemon(name)
            await self.finish_invocation(sandbox_record, clean_exit=False)
            raise
        await self.finish_invocation(sandbox_record, clean_exit=result.cleanup_confirmed)
        return result, sandbox_record

    async def start_bg_in_daemon(
        self,
        argv: Sequence[str],
        workspace: Path,
        *,
        owner,
        command: str,
        workdir: Path | None = None,
        timeout_seconds: float | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> tuple[str, dict]:
        """Start a run-scoped temporary background process inside the workspace container daemon."""
        from chagent.hostexec.daemon_client import ContainerDaemonClient, DaemonUnavailableError

        if not self.supports_bg_processes:
            raise ValueError("Container background processes are disabled")
        if owner is None:
            raise PermissionError("Background processes belong to a run")
        policy = self.policy(workspace, owner=owner)
        owner_key = str(owner)
        name = self.container_name(policy.workspace)
        verified = self._verified_runs.get(owner_key)
        if not (verified == (name, policy.workspace) and name not in self._cleanup_pending
                and name in self._environments):
            async with self._lease_lock(name):
                self._run_containers[owner_key] = name
            try:
                name = await self.ensure_container(policy.workspace)
                async with self._lease_lock(name):
                    self._run_containers[owner_key] = name
                self._verified_runs[owner_key] = (name, policy.workspace)
            except BaseException:
                async with self._lease_lock(name):
                    self._run_containers.pop(owner_key, None)
                self._verified_runs.pop(owner_key, None)
                raise
        cwd = validate_workspace(workdir or policy.workspace)
        if cwd != policy.workspace and not cwd.is_relative_to(policy.workspace):
            raise PermissionError("Command directory is outside workspace")

        client = self._daemons.get(name)
        if client is None:
            client = ContainerDaemonClient.for_container(name)
            self._daemons[name] = client
        try:
            await client.ensure_started()
        except DaemonUnavailableError as error:
            await self._close_daemon(name)
            raise RuntimeError("Container command daemon is unavailable for background processes") from error

        # Refresh live state before checking quota so naturally exited processes
        # release their slots without requiring an explicit process(action='read').
        await self.sync_bg_for_run(owner)
        existing = self._bg_runs.get(owner_key)
        if existing is not None:
            _, _, meta_map = existing
            live_ids = [pid for pid, meta in meta_map.items() if meta.get("running", True)]
            if len(live_ids) >= self.bg_max_per_run:
                raise RuntimeError(
                    f"This run already has {len(live_ids)} container background processes "
                    f"({', '.join(live_ids)}); stop one with process(action='stop') first"
                )

        scratch = f"/tmp/chagent-run-{owner}"
        env = {
            "PATH": "/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": scratch,
            "TMPDIR": scratch,
            "PYTHONPATH": str(policy.workspace),
            "LANG": "C.UTF-8",
        }
        process_id = "bg-" + uuid4().hex[:8]
        daemon_inst = getattr(client, "instance_id", None)
        if daemon_inst is None:
            raise RuntimeError("Container command daemon has no active instance identity")
        epoch = self._container_epochs.get(name, 0)
        # Register BEFORE sending start_bg RPC so cancellation, timeout, or
        # transport failure mid-handshake still forces run_id cleanup on release().
        prev = self._bg_attempted.get(owner_key)
        if prev is not None and prev[0] == name and prev[1] == epoch:
            prev_instances = prev[2]
        else:
            prev_instances = set()
        prev_instances.add(daemon_inst)
        self._bg_attempted[owner_key] = (name, epoch, prev_instances)
        existing_bg = self._bg_runs.get(owner_key)
        if existing_bg is not None and existing_bg[0] == name and existing_bg[1] == epoch:
            meta_map = existing_bg[2]
        else:
            meta_map = {}
            self._bg_runs[owner_key] = (name, epoch, meta_map)
        meta_map[process_id] = {
            "process_id": process_id,
            "command": command,
            "cwd": str(cwd),
            "started": monotonic(),
            "running": True,
            "daemon_instance_id": daemon_inst,
        }
        try:
            await client.start_bg(
                process_id=process_id,
                run_id=owner_key,
                argv=argv,
                cwd=str(cwd),
                env=env,
                control=f"{scratch}/bg/{process_id}",
                timeout_seconds=float(timeout_seconds or self.bg_wall_timeout),
                max_output_bytes=max_output_bytes,
            )
        except BaseException as error:
            if isinstance(error, DaemonUnavailableError):
                await self._close_daemon(name)
            # Only drop the local entry when the daemon explicitly reported a
            # pre-spawn OSError; on cancel/timeout/disconnect the remote child
            # may already be running and MUST be cleaned by stop_run_bg().
            if isinstance(error, RuntimeError) and not isinstance(error, DaemonUnavailableError) and str(error).startswith(("OSError:", "FileNotFoundError:", "PermissionError:")):
                meta_map.pop(process_id, None)
            raise
        sandbox_record = {
            **self.record(policy), "container": name, "process_id": process_id,
            "environment": self._environments.get(name),
        }
        return process_id, sandbox_record

    def list_bg_for_run(self, owner) -> list[dict]:
        entry = self._bg_runs.get(str(owner))
        if entry is None:
            return []
        _, _, meta_map = entry
        return [dict(meta) for meta in meta_map.values()]

    async def sync_bg_for_run(self, owner) -> list[dict]:
        """Refresh live process status from the container daemon for quota and list accuracy."""
        owner_key = str(owner)
        entry = self._bg_runs.get(owner_key)
        if entry is None:
            return []
        name, epoch, meta_map = entry
        if epoch < self._container_epochs.get(name, 0):
            self._bg_runs.pop(owner_key, None)
            return []
        client = self._daemons.get(name)
        if client is not None and client.alive:
            try:
                remote = await client.list_bg(run_id=owner_key)
                by_id = {item["id"]: item for item in remote}
                for pid, meta in meta_map.items():
                    info = by_id.get(pid)
                    if info is not None:
                        meta["running"] = bool(info.get("running", False))
                        meta["exit_code"] = info.get("exit_code")
                        meta["timed_out"] = bool(info.get("timed_out", False))
                        meta["stopped"] = bool(info.get("stopped", False))
                        meta["cursor"] = int(info.get("cursor", meta.get("cursor", 0)))
                        meta["dropped"] = int(info.get("dropped", meta.get("dropped", 0)))
            except (TimeoutError, RuntimeError, OSError):
                pass
        return [dict(meta) for meta in meta_map.values()]

    def has_bg_process(self, process_id: str, owner) -> bool:
        entry = self._bg_runs.get(str(owner))
        return entry is not None and process_id in entry[2]

    async def read_bg_in_daemon(self, process_id: str, owner, *, since: int = 0, wait_ms: int = 0):
        owner_key = str(owner)
        entry = self._bg_runs.get(owner_key)
        if entry is None or process_id not in entry[2]:
            raise LookupError(f"No container background process '{process_id}' in this run")
        name, _, meta_map = entry
        client = self._daemons.get(name)
        if client is None or not client.alive:
            raise RuntimeError("Container command daemon is no longer running")
        res = await client.read_bg(process_id=process_id, run_id=owner_key, since=since, wait_ms=wait_ms)
        meta_map[process_id]["running"] = res.running
        meta_map[process_id]["exit_code"] = res.exit_code
        meta_map[process_id]["cursor"] = res.cursor
        return res, dict(meta_map[process_id])

    async def stop_bg_in_daemon(self, process_id: str, owner):
        owner_key = str(owner)
        entry = self._bg_runs.get(owner_key)
        if entry is None or process_id not in entry[2]:
            raise LookupError(f"No container background process '{process_id}' in this run")
        name, _, meta_map = entry
        client = self._daemons.get(name)
        if client is None or not client.alive:
            meta_map[process_id]["running"] = False
            raise RuntimeError("Container command daemon is no longer running")
        res = await client.stop_bg(process_id=process_id, run_id=owner_key)
        meta_map[process_id]["running"] = False
        meta_map[process_id]["exit_code"] = res.exit_code
        meta_map[process_id]["cursor"] = res.cursor
        if not res.cleanup_confirmed:
            await self._mark_cleanup_pending(name)
        return res, dict(meta_map[process_id])

    async def _mark_cleanup_pending(self, name: str) -> None:
        self._cleanup_pending.add(name)
        if self.database is not None:
            try:
                async with self.database.connection() as connection:
                    await connection.execute(
                        "UPDATE workspace_containers SET cleanup_pending=true WHERE container_name=%s",
                        (name,),
                    )
            except Exception:
                pass

    async def stop_run_bg(self, owner) -> tuple[int, bool]:
        """Idempotently stop all container background processes owned by ``owner``.

        Never reports ``cleanup_confirmed=True`` when a background process may
        have been started on a daemon instance that has since died/restarted,
        or when the daemon is unreachable or fails to confirm exit. Stale calls
        for a container epoch that has already been rebuilt/reaped are no-ops so
        they cannot taint the replacement container.
        """
        owner_key = str(owner)
        entry = self._bg_runs.get(owner_key)
        attempted = self._bg_attempted.get(owner_key)
        if entry is None and attempted is None:
            return 0, True
        name = entry[0] if entry is not None else attempted[0]
        recorded_epoch = entry[1] if entry is not None else attempted[1]
        if recorded_epoch < self._container_epochs.get(name, 0):
            # Old container was already removed/rebuilt: discard stale records
            # without polluting the new container's cleanup_pending state.
            self._bg_runs.pop(owner_key, None)
            self._bg_attempted.pop(owner_key, None)
            return 0, True
        recorded_instances = set(attempted[2]) if attempted is not None else set()
        if entry is not None:
            for meta in entry[2].values():
                inst = meta.get("daemon_instance_id")
                if inst:
                    recorded_instances.add(inst)
        client = self._daemons.get(name)
        if client is None or not client.alive:
            await self._mark_cleanup_pending(name)
            return 0, False
        current_inst = getattr(client, "instance_id", None)
        instance_mismatch = (
            current_inst is None
            or not recorded_instances
            or any(inst != current_inst for inst in recorded_instances)
        )
        try:
            stopped, ok = await client.stop_run_bg(run_id=owner_key)
        except (TimeoutError, RuntimeError, OSError):
            await self._close_daemon(name)
            await self._mark_cleanup_pending(name)
            return 0, False
        if not ok or instance_mismatch:
            # Even if the new daemon returned (0, True), it cannot confirm that
            # processes launched by an earlier dead/restarted daemon exited.
            await self._mark_cleanup_pending(name)
            return stopped, False
        self._bg_runs.pop(owner_key, None)
        self._bg_attempted.pop(owner_key, None)
        return stopped, True


    async def support(self, policy: SandboxPolicy) -> SandboxSupport:
        if self.settings.host_controller:
            try:
                await self.ensure_container(policy.workspace)
            except (RuntimeError, ValueError, OSError) as error:
                return SandboxSupport(False, "docker", {"workspace_container": False}, str(error))
            return SandboxSupport(True, "docker", {"workspace_container": True})
        return SandboxSupport(policy.containerized, "container" if policy.containerized else "none", {},
                              "" if policy.containerized else "container boundary is required")

    async def audit(self, workspace: Path, *, owner=None) -> dict:
        policy = self.policy(workspace, owner=owner)
        support = await self.support(policy)
        return {**self.record(policy), "available": support.available,
                "checks": support.checks, "detail": support.detail}

    async def release(self, owner) -> None:
        owner_key = str(owner)
        _, bg_ok = await self.stop_run_bg(owner)
        name = self._run_containers.get(owner_key)
        if name is None:
            if not bg_ok:
                raise RuntimeError("Container background process cleanup could not be confirmed")
            return
        try:
            if not bg_ok or name in self._cleanup_pending:
                await self._mark_cleanup_pending(name)
                raise RuntimeError("Container cleanup_pending; run scratch retained")
            if self.database is not None:
                async with self.database.connection() as connection:
                    cursor = await connection.execute(
                        "SELECT invocation,control_path FROM container_invocations "
                        "WHERE run_id=%s AND NOT cleanup_confirmed", (owner,))
                    outstanding = await cursor.fetchall()
                for row in outstanding:
                    await self.finish_invocation({'container': name, 'invocation': str(row['invocation']),
                                                  'control_path': row['control_path']})
            path = f"/tmp/chagent-run-{owner}"
            code, output = await self._docker("exec", name, "rm", "-rf", "--", path)
            if code:
                raise OSError("Could not remove run scratch: " + output[-200:])
        finally:
            # Release this terminal run's active lease regardless of cleanup outcome.
            # Container isolation is enforced by _cleanup_pending / DB cleanup_pending,
            # so explicit rebuild_container() and reap_idle_containers() remain unblocked
            # once no real active run holds the container.
            async with self._lease_lock(name):
                self._run_containers.pop(owner_key, None)
                self._verified_runs.pop(owner_key, None)

    async def _remove_container(self, name: str, failure: str) -> None:
        """Delete a container; confirmed absence afterwards is the success condition.

        Two controllers share one Docker daemon. The loser of a race sees either
        "no such container" or "removal already in progress", and neither is a
        failure of its own cycle. An unconfirmable inspect (daemon unreachable,
        permission error, timeout) must NEVER be treated as confirmed absence.
        """
        self._invalidate_verified(name)
        await self._close_daemon(name)
        code, output = await self._docker("rm", "-f", name)
        if code == 0:
            return
        for _ in range(10):
            inspected = await self._inspect_container(name, parse_json=False)
            if inspected.presence is ContainerPresence.ABSENT:
                return
            if inspected.presence is ContainerPresence.UNKNOWN:
                raise RuntimeError(failure + (inspected.error or output[-200:]))
            await asyncio.sleep(0.2)
        raise RuntimeError(failure + output[-200:])

    async def _scoped_container_names(self, database, output):
        names = output.splitlines()
        if self.owner_guard is None:
            return names
        async with database.connection() as connection:
            cursor = await connection.execute("SELECT host_path FROM workspace_bindings")
            rows = await cursor.fetchall()
        allowed = set()
        for row in rows:
            try:
                self.owner_guard(Path(row['host_path']))
            except (PermissionError, ValueError, OSError):
                continue
            allowed.add('chagent-ws-' + sha256(os.fsencode(row['host_path'])).hexdigest()[:20])
        # Missing from this tenant's DB is *not* evidence that another user's
        # Docker container is an orphan. Do not inspect or execute in it either.
        return [name for name in names if name in allowed]

    async def reap_terminal_scratch(self, database) -> int:
        """Remove only scratch directories belonging to terminal database runs.

        A missing row is not proof that another controller is done with a run.
        Container and directory names are restricted before passing them to Docker.
        """
        if not self.settings.host_controller:
            return 0
        code, output = await self._docker("ps", "--filter", "label=chagent.workspace", "--format", "{{.Names}}")
        if code:
            raise RuntimeError("Could not list workspace containers: " + output[-200:])
        removed = 0
        for name in await self._scoped_container_names(database, output):
            if not re.fullmatch(r"chagent-ws-[0-9a-f]{20}", name):
                continue
            code, listing = await self._docker("exec", "--workdir", "/tmp", name, "ls", "-1", "/tmp")
            if code:
                continue
            candidates = []
            for entry in listing.splitlines():
                if not entry.startswith("chagent-run-"):
                    continue
                try:
                    owner = UUID(entry.removeprefix("chagent-run-"))
                except ValueError:
                    continue
                if entry != f"chagent-run-{owner}" or str(owner) in self._run_containers:
                    continue
                candidates.append(owner)
            if not candidates:
                continue
            async with database.connection() as connection:
                cursor = await connection.execute(
                    "SELECT id FROM runs WHERE id = ANY(%s) AND status IN ('completed','failed','cancelled','interrupted')",
                    (candidates,))
                terminal = {row["id"] for row in await cursor.fetchall()}
            for owner in candidates:
                if owner not in terminal:
                    continue
                async with database.connection() as connection:
                    cursor = await connection.execute(
                        "SELECT invocation FROM container_invocations WHERE run_id=%s AND NOT cleanup_confirmed",
                        (owner,))
                    if await cursor.fetchone():
                        continue
                status, _ = await self._docker("exec", name, "rm", "-rf", "--", f"/tmp/chagent-run-{owner}")
                removed += status == 0
        return removed

    async def reap_idle_containers(self, database, idle_seconds: int) -> int:
        """Reap registered idle containers after rechecking leases and identity."""
        if not self.settings.host_controller or idle_seconds == 0:
            return 0
        async with database.connection() as connection:
            cursor = await connection.execute(
                "SELECT c.workspace_id,c.container_name,b.host_path,b.device,b.inode "
                "FROM workspace_containers c JOIN workspace_bindings b ON b.workspace_id=c.workspace_id "
                "WHERE b.state='active' AND c.state <> 'reaped' "
                "AND c.last_used_at < now() - make_interval(secs => %s)", (idle_seconds,))
            candidates = await cursor.fetchall()
        reaped = 0
        for row in candidates:
            name, root = row["container_name"], Path(row["host_path"])
            if self.owner_guard is not None:
                try:
                    self.owner_guard(root)
                except (PermissionError, ValueError, OSError):
                    continue
            if not re.fullmatch(r"chagent-ws-[0-9a-f]{20}", name):
                continue
            async with self._lease_lock(name):
                if self._site_uses.get(name) or name in self._run_containers.values():
                    continue
                async with self._locks.setdefault(name, asyncio.Lock()):
                    # A command may have touched the row after the first query.
                    async with database.connection() as connection:
                        cursor = await connection.execute(
                            "SELECT c.last_used_at < now() - make_interval(secs => %s) AS expired, "
                            "c.cleanup_pending, "
                            "EXISTS (SELECT 1 FROM runs r JOIN sessions s ON s.id=r.session_id "
                            "WHERE s.workspace_id=c.workspace_id AND r.status IN ('queued','running')) AS active_run, "
                            "EXISTS (SELECT 1 FROM workspace_services ws WHERE ws.workspace_id=c.workspace_id "
                            "AND ws.status IN ('starting','running')) AS active_site "
                            "FROM workspace_containers c WHERE c.workspace_id=%s AND c.container_name=%s",
                            (idle_seconds, row["workspace_id"], name))
                        guard = await cursor.fetchone()
                    if guard is None or not guard["expired"] or guard["active_run"] or guard["active_site"]:
                        continue
                    try:
                        stat = root.stat()
                    except OSError:
                        continue
                    if (stat.st_dev, stat.st_ino) != (row["device"], row["inode"]):
                        continue
                    inspected = await self._inspect_container(name)
                    if inspected.presence is ContainerPresence.UNKNOWN:
                        # Conservative: never clear isolation or mark reaped when Docker state is unknown.
                        continue
                    if inspected.presence is ContainerPresence.ABSENT:
                        # Externally removed: reconcile the database, no Docker deletion.
                        new_epoch = self._container_epochs.get(name, 0) + 1
                        self._container_epochs[name] = new_epoch
                        self._cleanup_pending.discard(name)
                        self._clear_container_bg_state(name, before_epoch=new_epoch)
                        async with database.connection() as connection:
                            await connection.execute(
                                "UPDATE container_invocations SET cleanup_confirmed=true WHERE container_name=%s", (name,))
                            await connection.execute(
                                "UPDATE workspace_containers SET state='reaped',cleanup_pending=false WHERE workspace_id=%s",
                                (row["workspace_id"],))
                        continue
                    details = inspected.details
                    assert details is not None
                    expected_hash = sha256(os.fsencode(root)).hexdigest()
                    mounts = details.get("Mounts") or []
                    if (details.get("Config", {}).get("Labels", {}).get("chagent.workspace") != expected_hash
                            or name != "chagent-ws-" + expected_hash[:20]
                            or not any(m.get("Type") == "bind" and m.get("Source") == str(root)
                                       and m.get("Destination") == str(root) for m in mounts)):
                        continue
                    if await self._site_worker_running(name):
                        continue
                    is_pending = bool(guard.get("cleanup_pending")) or name in self._cleanup_pending
                    if details.get("State", {}).get("Running"):
                        await self._close_daemon(name)
                        if not is_pending:
                            code, processes = await self._docker("top", name)
                            if code or len(processes.splitlines()) > 2:
                                continue
                    await self._remove_container(name, "Could not reap workspace container: ")
                    new_epoch = self._container_epochs.get(name, 0) + 1
                    self._container_epochs[name] = new_epoch
                    self._cleanup_pending.discard(name)
                    self._clear_container_bg_state(name, before_epoch=new_epoch)
                    async with database.connection() as connection:
                        await connection.execute(
                            "UPDATE container_invocations SET cleanup_confirmed=true WHERE container_name=%s", (name,))
                        await connection.execute(
                            "UPDATE workspace_containers SET state='reaped',cleanup_pending=false WHERE workspace_id=%s",
                            (row["workspace_id"],))
                    reaped += 1
        return reaped

    async def _site_worker_running(self, name: str) -> bool:
        """Conservatively protect a live site even if its DB row is stale."""
        for path in ("/cache/site/chagent-site.json", "/tmp/chagent-site.json"):
            code, raw = await self._docker("exec", "--workdir", "/tmp", name, "cat", path)
            if code:
                continue
            try:
                state = json.loads(raw)
                if state.get("state") not in {"running", "starting"}:
                    return False
                pid = str(state["worker_pid"])
                code, stat = await self._docker("exec", "--workdir", "/tmp", name,
                                                "cat", f"/proc/{pid}/stat")
                if code:
                    return False
                start = stat.rsplit(") ", 1)[1].split()[19]
                return not state.get("worker_start") or start == state["worker_start"]
            except (ValueError, KeyError, IndexError):
                return True
        return False

    async def reap_orphan_containers(self, database) -> int:
        """Remove unbound Chagent containers only when ownership is unambiguous."""
        if not self.settings.host_controller:
            return 0
        code, output = await self._docker("ps", "-a", "--filter", "label=chagent.workspace", "--format", "{{.Names}}")
        if code:
            raise RuntimeError("Could not list workspace containers: " + output[-200:])
        removed = 0
        for name in await self._scoped_container_names(database, output):
            if not re.fullmatch(r"chagent-ws-[0-9a-f]{20}", name):
                continue
            async with self._lease_lock(name):
                if self._site_uses.get(name) or name in self._run_containers.values():
                    continue
                async with self._locks.setdefault(name, asyncio.Lock()):
                    inspected = await self._inspect_container(name)
                    if inspected.presence is not ContainerPresence.EXISTS or inspected.details is None:
                        continue
                    details = inspected.details
                    mounts = details.get("Mounts") or []
                    binds = [m for m in mounts if m.get("Type") == "bind"]
                    if len(binds) != 1 or len(mounts) != 2 or not any(
                            m.get("Type") == "volume" and m.get("Destination") == "/cache" for m in mounts):
                        continue
                    root = binds[0].get("Source", "")
                    if binds[0].get("Destination") != root or not root.startswith("/"):
                        continue
                    expected_hash = sha256(os.fsencode(root)).hexdigest()
                    if (name != "chagent-ws-" + expected_hash[:20]
                            or details.get("Config", {}).get("Labels", {}).get("chagent.workspace") != expected_hash):
                        continue
                    async with database.connection() as connection:
                        cursor = await connection.execute(
                            "SELECT b.state, "
                            "EXISTS (SELECT 1 FROM runs r JOIN sessions s ON s.id=r.session_id "
                            "WHERE s.workspace_id=w.id AND r.status IN ('queued','running')) AS active_run, "
                            "EXISTS (SELECT 1 FROM workspace_services ws WHERE ws.workspace_id=w.id "
                            "AND ws.status IN ('starting','running')) AS active_site "
                            "FROM workspaces w LEFT JOIN workspace_bindings b ON b.workspace_id=w.id "
                            "WHERE w.root_path=%s", (root,))
                        row = await cursor.fetchone()
                    if row is not None and (row["state"] == "active" or row["active_run"] or row["active_site"]):
                        continue
                    if details.get("State", {}).get("Running"):
                        code, listing = await self._docker("exec", "--workdir", "/tmp", name, "ls", "-1", "/tmp")
                        if code or any(re.fullmatch(r"chagent-run-[0-9a-f-]{36}", entry)
                                       for entry in listing.splitlines()):
                            continue
                        code, state = await self._docker("exec", "--workdir", "/tmp", name, "cat", "/cache/site/chagent-site.json")
                        if code:
                            code, state = await self._docker("exec", "--workdir", "/tmp", name, "cat", "/tmp/chagent-site.json")
                        if code == 0:
                            try:
                                if json.loads(state).get("state") in {"running", "starting"}:
                                    continue
                            except ValueError:
                                continue
                        await self._close_daemon(name)
                        code, processes = await self._docker("top", name)
                        if code or len(processes.splitlines()) > 2:
                            # The managed base container has only sleep infinity.
                            continue
                    await self._remove_container(name, "Could not reap orphan container: ")
                    removed += 1
        return removed

    async def container_inventory(self, database) -> list[dict]:
        """Read-only labeled Docker inventory for the host controller."""
        if not self.settings.host_controller:
            return []
        async with database.connection() as connection:
            cursor = await connection.execute("SELECT host_path,state FROM workspace_bindings")
            bindings = {sha256(os.fsencode(row["host_path"])).hexdigest(): row["state"]
                        for row in await cursor.fetchall()}
        code, output = await self._docker("ps", "-a", "--filter", "label=chagent.workspace", "--format", "{{.Names}}")
        if code:
            raise RuntimeError("Could not list workspace containers: " + output[-200:])
        items = []
        for name in await self._scoped_container_names(database, output):
            if not re.fullmatch(r"chagent-ws-[0-9a-f]{20}", name):
                continue
            inspected = await self._inspect_container(name)
            if inspected.presence is not ContainerPresence.EXISTS or inspected.details is None:
                continue
            details = inspected.details
            label = details.get("Config", {}).get("Labels", {}).get("chagent.workspace", "")
            if not re.fullmatch(r"[0-9a-f]{64}", label) or name != "chagent-ws-" + label[:20]:
                continue
            items.append({"name": name, "running": bool(details.get("State", {}).get("Running")),
                          "binding": bindings.get(label, "missing"),
                          "orphan_candidate": bindings.get(label) != "active"})
        return items

    def close(self) -> None:
        for client in list(self._daemons.values()):
            process = getattr(client, "_process", None)
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except OSError:
                    pass
        self._daemons.clear()
