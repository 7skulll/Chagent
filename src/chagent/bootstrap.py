"""Construct the minimal runnable agent from explicit dependencies."""

from chagent.agent.runner import AgentRunner
from chagent.context.builder import BasicContextBuilder
from chagent.context.manager import ContextManager
from chagent.domain.json_types import JsonObject
from chagent.domain.context import ContextPolicy
from chagent.domain.summaries import CompactionPolicy
from chagent.context.tokens import TokenCounter, select_counter
from chagent.memory.worker import MemoryWorker
from chagent.models.base import Model, ModelClient
from chagent.models.fake import FakeModelClient
from chagent.models.http import HTTPModelClient
from chagent.storage.database import Database
from chagent.storage.memory_jobs import MemoryJobRepository
from chagent.storage.repositories import ConversationRepository, RunRepository
from chagent.storage.summaries import SummaryRepository
from chagent.storage.artifacts import ArtifactRepository, inline_bytes_for
from chagent.tools.builtin import create_builtin_registry
from chagent.tools.executor import ToolExecutor
from chagent.tools.processes import ProcessManager
from chagent.tools.sandbox import Sandbox
from chagent.tools.web import WebAccess
from chagent.domain.memories import MemoryPolicy
from chagent.memory.service import MemoryService
from chagent.storage.approvals import ApprovalRepository
from chagent.storage.memories import MemoryRepository
from chagent.tools.approvals import ApprovalBroker
from chagent.tools.policy import ApprovalPolicy


def _tool_faces(
    database: Database, *, code_mode: bool, allow_host_commands: bool,
    sandbox: Sandbox | None, processes: ProcessManager, web: WebAccess | None,
    include_echo: bool, single_face: bool = False,
    allow_workspace_writes: bool = True,
    process_stdin: bool = True,
    versioned_files: bool = False,
    unified: bool = False,
    containerized: bool = False,
    host_exec: tuple[str, str] | None = None,
    native_host_exec: bool = False,
    defer_tools: bool = False,
    history_tools: bool = True,
    include_skills: bool = True,
) -> dict[str, ToolExecutor]:
    """Build a unified executor or diagnostic mode-specific executors.

    Two layers, as the design requires: the registry omits the tools a mode may
    not use, and the executor is bound to that registry so a call naming an
    absent tool is an unknown tool rather than a permission decision.

    Reads and workspace writes are in both faces; ``allow_workspace_writes=False``
    keeps a face read-only. ``process_stdin`` is independent of both.

    ``single_face`` is for the deterministic harness only: it names a tool, so it
    keeps the code face and the runner never resolves by session mode.
    """
    if unified and not code_mode:
        raise ValueError("Unified execution requires CHAGENT_CODE_MODE=on")
    if unified and (not allow_host_commands or not allow_workspace_writes):
        raise ValueError("Unified execution requires host commands and workspace writes")
    if unified and (sandbox is None or not containerized or not sandbox.settings.allows_execution):
        raise ValueError("Unified execution requires a writable container boundary")
    if code_mode and allow_host_commands and not single_face and not unified:
        raise ValueError("Model-driven code execution requires the unified container boundary")
    if unified:
        modes = ("work",)
    elif single_face:
        modes = ("code",)
    else:
        modes = ("work", "code") if code_mode else ("work",)
    faces = {}
    for mode in modes:
        registry = create_builtin_registry(
            mode=mode, allow_host_commands=allow_host_commands,
            unified=unified,
            containerized=containerized,
            allow_workspace_writes=allow_workspace_writes,
            process_stdin=process_stdin, versioned_files=versioned_files,
            artifacts=ArtifactRepository(database), sandbox=sandbox,
            processes=processes, web=web, include_echo=include_echo, include_skills=include_skills,
            host_exec=host_exec, native_host_exec=native_host_exec,
            defer_tools=defer_tools, history_tools=history_tools,
        )
        faces[mode] = ToolExecutor(registry, allow_host_commands=allow_host_commands)
    if unified:
        # Old session rows retain their mode for history, but share one executor.
        faces["code"] = faces["work"]
    return faces


def create_demo_runner(
    database: Database, *, tool_name: str = "echo", tool_arguments: JsonObject | None = None,
    allow_host_commands: bool = False,
    context_policy: ContextPolicy | None = None, token_counter: TokenCounter | None = None,
    compaction_policy: CompactionPolicy | None = None,
    max_turns: int = 48,
    memory_policy: MemoryPolicy | None = None,
    max_tool_concurrency: int = 4,
    memory_worker_concurrency: int = 1,
    sandbox: Sandbox | None = None,
    approval_policy: ApprovalPolicy | None = None,
    approval_timeout: float = 300.0,
    wall_timeout: float = 3600.0,
    approval_grace: float = 10.0,
    approval_decider=None,
    approval_remote: bool = True,
    process_wall_timeout: float = 600.0,
    max_processes: int = 4,
    web: WebAccess | None = None,
    work_only: bool = False,
    allow_workspace_writes: bool = True,
    versioned_files: bool = False,
    defer_tools: bool = False,
) -> AgentRunner:
    return create_runner(
        database, Model(id="fake-echo", provider="local-test", api="fake", context_window=12_288, max_tokens=512),
        FakeModelClient(tool_name, tool_arguments), allow_host_commands=allow_host_commands,
        context_policy=context_policy, token_counter=token_counter, compaction_policy=compaction_policy, timeout=60, max_turns=max_turns,
        memory_policy=memory_policy,
        max_tool_concurrency=max_tool_concurrency,
        memory_worker_concurrency=memory_worker_concurrency,
        sandbox=sandbox,
        approval_policy=approval_policy, approval_timeout=approval_timeout,
        wall_timeout=wall_timeout,
        approval_grace=approval_grace,
        approval_decider=approval_decider, approval_remote=approval_remote,
        process_wall_timeout=process_wall_timeout, max_processes=max_processes,
        web=web,
        # The deterministic client calls one tool by name and a probe must be able
        # to name a write tool against a repository-created (work) session, so
        # this harness keeps the full face. Mode gating is a property of sessions
        # a model drives; it is asserted on ``create_runner`` and on
        # ``create_builtin_registry``, not here.
        code_mode=not work_only, single_face=not work_only,
        allow_workspace_writes=allow_workspace_writes, versioned_files=versioned_files,
        defer_tools=defer_tools,
        history_tools=False,
        # Deterministic probes exercise one named tool; workflow catalogs would
        # change their measured context budget without being used by the client.
        include_skills=False,
        # ``echo`` is the neutral tool that needs no filesystem: this is the only
        # path that gets it.
        include_echo=True,
    )


def create_runner(
    database: Database, model: Model, client: ModelClient, *, allow_host_commands: bool = False,
    context_policy: ContextPolicy | None = None, token_counter: TokenCounter | None = None,
    timeout: float = 600,
    wall_timeout: float = 3600.0,
    compaction_policy: CompactionPolicy | None = None,
    max_turns: int = 48,
    memory_policy: MemoryPolicy | None = None,
    max_tool_concurrency: int = 4,
    memory_worker_concurrency: int = 1,
    sandbox: Sandbox | None = None,
    approval_policy: ApprovalPolicy | None = None,
    approval_timeout: float = 300.0,
    approval_grace: float = 10.0,
    approval_decider=None,
    approval_remote: bool = True,
    process_wall_timeout: float = 600.0,
    max_processes: int = 4,
    web: WebAccess | None = None,
    include_echo: bool = False,
    code_mode: bool = False,
    allow_workspace_writes: bool = True,
    single_face: bool = False,
    process_stdin: bool = True,
    versioned_files: bool = False,
    unified: bool = False,
    containerized: bool = False,
    host_exec: tuple[str, str] | None = None,
    native_host_exec: bool = False,
    defer_tools: bool = False,
    history_tools: bool = True,
    include_skills: bool = True,
    working_directory: str = ".",
) -> AgentRunner:
    if single_face and not isinstance(client, FakeModelClient):
        raise ValueError("single_face is reserved for the deterministic diagnostic client")
    # One manager per runner: process ownership is per run, and the runner is
    # the only object that knows when a run ends.
    processes = ProcessManager(wall_timeout=process_wall_timeout, max_per_run=max_processes)
    faces = _tool_faces(database, code_mode=code_mode, allow_host_commands=allow_host_commands,
                        sandbox=sandbox, processes=processes, web=web, include_echo=include_echo,
                        single_face=single_face, allow_workspace_writes=allow_workspace_writes,
                        process_stdin=process_stdin, versioned_files=versioned_files,
                        unified=unified, containerized=containerized, host_exec=host_exec,
                        native_host_exec=native_host_exec,
                        defer_tools=defer_tools, history_tools=history_tools, include_skills=include_skills)
    # The runner's own executor is the fallback for callers that build a runner
    # without faces; a single-face harness has nothing to resolve.
    default_face = faces.get("work") or next(iter(faces.values()))
    builder = BasicContextBuilder(policy=context_policy or ContextPolicy.from_env(),
                                  counter=token_counter or select_counter(model))
    conversations = ConversationRepository(database)
    runs = RunRepository(database, inline_bytes=inline_bytes_for(builder.input_budget(model)))
    if isinstance(client, HTTPModelClient):
        async def outbound_audit(run_id, purpose):
            await runs.audit_event(run_id, "model_export_blocked", {"purpose": purpose, "reason": "protected_path"})
        client.outbound_audit = outbound_audit
    jobs = MemoryJobRepository(database)
    memory_service = MemoryService(MemoryRepository(database), conversations, runs, builder.counter,
                                   policy=memory_policy, jobs=jobs)
    runner = AgentRunner(
        model=model, client=client, context=builder,
        working_directory=working_directory,
        tools=(faces.get("code") or default_face) if single_face else default_face,        conversations=conversations, runs=runs,
        context_manager=ContextManager(builder, conversations, runs, SummaryRepository(database), policy=compaction_policy,
                                       modes=tuple(faces)),
        memory_service=memory_service,
        timeout=timeout,
        wall_timeout=wall_timeout,
        max_turns=max_turns,
        max_tool_concurrency=max_tool_concurrency,
    )
    # Approval questions are asked by the scheduler before it takes execution
    # resources; the broker owns the wait and the single-use grant.
    runner.scheduler.policy = approval_policy or ApprovalPolicy()
    runner.scheduler.approvals = ApprovalBroker(
        ApprovalRepository(database, runs), runs, timeout=approval_timeout,
        decider=approval_decider, remote=approval_remote, grace=approval_grace,
    )
    runner.scheduler.sandbox_mode = ("managed-container" if sandbox is not None and sandbox.settings.host_controller
                                     else sandbox.settings.mode if sandbox is not None else "off")
    # Per-session mode resolution: a single face harness has nothing to resolve.
    runner.tool_faces = None if single_face else faces
    runner.unified = unified
    # One worker per runner: it reads model/client at call time, so a replaced
    # client (test doubles, provider switch) applies to extraction as well.
    runner.sandbox = sandbox
    runner.processes = processes
    runner.memory_worker = MemoryWorker(
        jobs, memory_service, runner,
        concurrency=memory_worker_concurrency,
        lease_seconds=max(60.0, memory_service.policy.timeout * 3),
        retry_delay=5.0,
    )
    return runner


def create_task_runner(database: Database, model: Model, client: ModelClient, *,
                       task, session_id, control_workspace, max_turns=48,
                       timeout=600, wall_timeout=3600) -> AgentRunner:
    """Controlled internal task profile. Does not install local builtin tools.

    One fresh task and empty session-control directory per run. The caller owns
    collection and final topology cleanup; this runner only reaps its invocations.
    E1 fixes memory/compaction off so deterministic diagnostics spend no extra calls.
    """
    from chagent.hostexec.task_runner import TaskExecution
    execution = TaskExecution(task, session_id, control_workspace)
    return create_bound_runner(database, model, client, execution=execution,
        max_turns=max_turns, timeout=timeout, wall_timeout=wall_timeout)


def create_bound_runner(database: Database, model: Model, client: ModelClient, *,
                        execution, max_turns, timeout, wall_timeout,
                        context_policy: ContextPolicy | None = None) -> AgentRunner:
    """Assemble a run using only the supplied task-bound execution capabilities."""
    builder = BasicContextBuilder(policy=context_policy or ContextPolicy.from_env(),
                                  counter=select_counter(model))
    runs = RunRepository(database, inline_bytes=inline_bytes_for(builder.input_budget(model)))
    if isinstance(client, HTTPModelClient):
        async def outbound_audit(run_id, purpose):
            await runs.audit_event(run_id, 'model_export_blocked', {'purpose': purpose, 'reason': 'protected_path'})
        client.outbound_audit = outbound_audit
    return AgentRunner(model=model, client=client, context=builder,
        tools=ToolExecutor(execution.registry()), conversations=ConversationRepository(database),
        runs=runs, max_turns=max_turns, timeout=timeout, wall_timeout=wall_timeout,
        max_tool_concurrency=1, task_execution=execution)
