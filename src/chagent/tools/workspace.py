"""Small POSIX filesystem accessor using directory-relative, no-follow operations.

This is a file-tool boundary, not an OS sandbox for arbitrary processes.
"""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import stat
from threading import Condition, RLock, get_ident
from time import monotonic
from functools import wraps
from uuid import uuid4

from chagent.boundaries import validate_workspace, validate_file_identity


class _WorkspaceCoordinator:
    """Writer-preferring reentrant RWLock + lexicographical per-path RLocks per workspace.

    Exclusive mode (``exclusive()``) serializes structural workspace operations
    (rename, trash/restore, directory listing, fallback writes) against all
    other writers. Shared path mode (``paths(targets)``) allows concurrent
    writes to distinct canonical paths while strictly serializing overlapping
    paths in lexicographical order.
    """

    def __init__(self) -> None:
        self._cond = Condition(RLock())
        self._excl_owner: int | None = None
        self._excl_depth: int = 0
        self._waiting_excl: int = 0
        self._shared_owners: dict[int, int] = {}
        self._path_locks: dict[str, RLock] = {}
        self._path_refs: dict[str, int] = {}

    @contextmanager
    def exclusive(self):
        tid = get_ident()
        with self._cond:
            if self._excl_owner == tid:
                self._excl_depth += 1
            else:
                if tid in self._shared_owners:
                    raise RuntimeError("Cannot upgrade shared path lock to exclusive workspace lock")
                self._waiting_excl += 1
                try:
                    while self._excl_owner is not None or self._shared_owners:
                        self._cond.wait()
                    self._excl_owner = tid
                    self._excl_depth = 1
                finally:
                    self._waiting_excl -= 1
                    self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._excl_depth -= 1
                if self._excl_depth == 0:
                    self._excl_owner = None
                    self._cond.notify_all()

    @contextmanager
    def paths(self, targets):
        ordered = sorted({str(p) for p in targets if p})
        tid = get_ident()
        already_exclusive = False
        with self._cond:
            if self._excl_owner == tid:
                already_exclusive = True
            else:
                if tid in self._shared_owners:
                    self._shared_owners[tid] += 1
                else:
                    while self._excl_owner is not None or self._waiting_excl > 0:
                        self._cond.wait()
                    self._shared_owners[tid] = 1
                for path in ordered:
                    self._path_refs[path] = self._path_refs.get(path, 0) + 1
                    self._path_locks.setdefault(path, RLock())
                locks = [self._path_locks[path] for path in ordered]
        if already_exclusive:
            yield
            return
        try:
            with ExitStack() as stack:
                for lock in locks:
                    stack.enter_context(lock)
                yield
        finally:
            with self._cond:
                for path in ordered:
                    rem = self._path_refs.get(path, 1) - 1
                    if rem <= 0:
                        self._path_refs.pop(path, None)
                        self._path_locks.pop(path, None)
                    else:
                        self._path_refs[path] = rem
                depth = self._shared_owners.get(tid, 1) - 1
                if depth <= 0:
                    self._shared_owners.pop(tid, None)
                else:
                    self._shared_owners[tid] = depth
                if not self._shared_owners:
                    self._cond.notify_all()


_COORDINATORS: dict[str, _WorkspaceCoordinator] = {}
_LOCK_GUARD = RLock()


def _coordinator(root) -> _WorkspaceCoordinator:
    key = str(root)
    with _LOCK_GUARD:
        return _COORDINATORS.setdefault(key, _WorkspaceCoordinator())


def workspace_lock(root):
    """Exclusive workspace lock context manager (reentrant per thread)."""
    return _coordinator(root).exclusive()


def workspace_paths_lock(root, paths):
    """Shared-workspace + lexicographical per-path lock context manager."""
    return _coordinator(root).paths(paths)


def _path_write_locks_enabled() -> bool:
    raw = os.environ.get("CHAGENT_PATH_WRITE_LOCKS", "true").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def coordinated(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with workspace_lock(self.root):
            return method(self, *args, **kwargs)
    return call


def path_coordinated(method):
    """Acquire per-path lock for single-path file mutations when path locks are enabled."""
    @wraps(method)
    def call(self, path, *args, **kwargs):
        if _path_write_locks_enabled():
            try:
                parts = self.parts(path)
            except (ValueError, PermissionError, OSError):
                parts = ()
            if parts:
                with workspace_paths_lock(self.root, ("/".join(parts),)):
                    return method(self, path, *args, **kwargs)
        with workspace_lock(self.root):
            return method(self, path, *args, **kwargs)
    return call


MAX_FILE_BYTES = 1_048_576


class WorkspaceFS:
    def __init__(self, root: Path, *, expected_identity: tuple[int, int] | None = None):
        if os.name != "posix":
            raise RuntimeError("Workspace file tools currently require POSIX directory descriptors")
        self.logical_root = root.expanduser().absolute()
        self.root = validate_workspace(self.logical_root)
        info = self.root.stat()
        self.identity = (info.st_dev, info.st_ino)
        if expected_identity is not None and self.identity != expected_identity:
            raise PermissionError("Workspace directory was replaced")
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("Workspace must be a directory")

    def parts(self, path: str) -> tuple[str, ...]:
        value = Path(path)
        if value.is_absolute():
            try:
                value = value.relative_to(self.logical_root)
            except ValueError:
                try:
                    value = value.relative_to(self.root)
                except ValueError:
                    raise PermissionError("Path is outside the session workspace") from None
        if ".." in value.parts:
            raise PermissionError("Parent traversal is not allowed")
        if value.parts[:2] == (".chagent", "trash"):
            raise PermissionError("Workspace trash is reserved for file recovery")
        return value.parts

    @contextmanager
    def directory(self, parts: tuple[str, ...]):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if validate_workspace(self.logical_root) != self.root:
            raise PermissionError("Workspace path changed")
        descriptor = os.open(self.root, flags)
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != self.identity:
                raise PermissionError("Workspace directory was replaced")
            for part in parts:
                next_descriptor = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_descriptor
            yield descriptor
        finally:
            os.close(descriptor)

    @contextmanager
    def parent(self, path: str):
        parts = self.parts(path)
        if not parts:
            raise ValueError("A file path is required")
        with self.directory(parts[:-1]) as descriptor:
            yield descriptor, parts[-1]

    def _read_at(self, parent: int, name: str, limit: int = MAX_FILE_BYTES, *, prefix=False) -> tuple[bytes, int]:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            validate_file_identity(info)
            data = stream.read(limit + 1)
            if not prefix and len(data) > limit:
                raise ValueError(f"File exceeds the {limit} byte file-tool limit")
            return data, stat.S_IMODE(info.st_mode) & 0o777

    def read_prefix(self, path: str, limit: int) -> bytes:
        """Bounded preview, with the same identity checks as a full read."""
        if not 0 <= limit <= MAX_FILE_BYTES:
            raise ValueError("Invalid file preview size")
        with self.parent(path) as (parent, name):
            return self._read_at(parent, name, limit, prefix=True)[0][:limit]

    def read(self, path: str, *, limit: int = MAX_FILE_BYTES) -> bytes:
        """Read one file; ``limit`` is raised only for formats that get parsed."""
        with self.parent(path) as (parent, name):
            return self._read_at(parent, name, limit)[0]

    @path_coordinated
    def write(
        self, path: str, data: bytes, *, overwrite: bool = False, expected_hash: str | None = None,
        limit: int = MAX_FILE_BYTES,
    ) -> str:
        if len(data) > limit:
            raise ValueError(f"Content exceeds the {limit} byte limit")
        with self.parent(path) as (parent, name):
            mode = 0o600
            try:
                # Same limit as the write, so an oversized existing file is
                # reported as "exists" rather than as a size violation.
                current, mode = self._read_at(parent, name, limit)
            except FileNotFoundError:
                if expected_hash is not None:
                    raise ValueError("Expected file no longer exists") from None
            else:
                if not overwrite:
                    raise FileExistsError("File exists; explicit overwrite is required")
                if expected_hash is not None and sha256(current).hexdigest() != expected_hash:
                    raise ValueError("File changed since it was read; read it again before editing")
            temporary = ".chagent-" + uuid4().hex
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fchmod(stream.fileno(), mode)
                    os.fsync(stream.fileno())
                if overwrite:
                    # Replacement never writes through the destination inode or a hard link.
                    if expected_hash is not None:
                        latest, _ = self._read_at(parent, name, limit)
                        if sha256(latest).hexdigest() != expected_hash:
                            raise ValueError("File changed while preparing the edit")
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                else:
                    os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                os.fsync(parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass
        return sha256(data).hexdigest()

    @path_coordinated
    def remove(self, path: str, *, expected_hash: str | None = None) -> None:
        """Unlink one regular file; symlinks and directories are never followed."""
        with self.parent(path) as (parent, name):
            current, _ = self._read_at(parent, name)
            if expected_hash is not None and sha256(current).hexdigest() != expected_hash:
                raise ValueError("File changed since it was read")
            os.unlink(name, dir_fd=parent)
            os.fsync(parent)

    def walk(self, parts=(), *, skipped=frozenset(), max_paths=50_000, max_depth=None, deadline=None):
        pending = [parts]
        visited = 0
        while pending:
            current = pending.pop()
            with self.directory(current) as descriptor:
                with os.scandir(descriptor) as entries:
                    # Budgeted map scans sort the bounded result after traversal.
                    ordered = sorted(entries, key=lambda e: e.name) if deadline is None else entries
                    for entry in ordered:
                        if deadline is not None and monotonic() >= deadline:
                            return
                        visited += 1
                        if visited > max_paths:
                            raise ValueError("Workspace search path limit exceeded; narrow the base")
                        info = entry.stat(follow_symlinks=False)
                        path = (*current, entry.name)
                        if stat.S_ISLNK(info.st_mode):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            if entry.name not in skipped and (max_depth is None or len(path) < max_depth):
                                pending.append(path)
                            yield path, True
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink == 1:
                                yield path, False
