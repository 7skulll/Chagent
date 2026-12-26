"""Invocation-local capabilities supplied by the runner, never by model arguments."""

from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from uuid import UUID


@dataclass(slots=True)
class DeferredTools:
    """Tool names the model has asked to see during this run.

    Shared by value: ``RunState`` owns the instance and hands the same object to
    every ``ToolContext`` of the run, so a tool can record what it loaded without
    the runner having to parse its output afterwards.
    """

    names: set[str] = field(default_factory=set)


@dataclass(slots=True)
class FileVersionTracker:
    """SHA-256 digests observed by file tools during one run.

    Shared by value between ``RunState`` and every ``ToolContext`` of the run
    so optimistic locking is enforced server-side without asking the model to
    copy 64-character hashes into tool arguments.
    """

    digests: dict[str, str] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def record(self, relative_path: str, digest: str) -> None:
        with self._lock:
            self.digests[relative_path] = digest

    def forget(self, relative_path: str) -> None:
        with self._lock:
            self.digests.pop(relative_path, None)

    def get(self, relative_path: str) -> str | None:
        with self._lock:
            return self.digests.get(relative_path)


#: Backward-compatible alias.
FileVersions = FileVersionTracker


@dataclass(frozen=True, slots=True)
class ToolContext:
    workspace: Path
    session_id: UUID | None = None
    run_id: UUID | None = None
    workspace_id: UUID | None = None
    workspace_identity: tuple[int, int] | None = None
    #: Present only when the run declares tools on demand.
    deferred: DeferredTools | None = None
    #: Run-scoped read/write SHA-256 cache for automatic optimistic locking.
    file_versions: FileVersionTracker = field(default_factory=FileVersionTracker)
    user_skills: dict | None = None
    loaded_user_skills: set[str] = field(default_factory=set)
    #: Controller-owned disposable task binding; absent in the default product profile.
    task_id: str | None = None
