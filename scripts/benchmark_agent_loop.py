"""Offline AgentRunner._loop benchmark with real context, tools and scheduling.

Run with PYTHONPATH=src python scripts/benchmark_agent_loop.py.
Only provider responses and persistence are simulated.
"""

import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from timeit import repeat
from uuid import uuid4

from benchmark_context import history
from chagent.agent.runner import AgentRunner
from chagent.agent.types import RunState
from chagent.context.builder import BasicContextBuilder
from chagent.context.manager import ContextManager
from chagent.domain.summaries import CompactionPolicy
from chagent.domain.messages import AssistantMessage, TextContent, ToolCall, UserMessage
from chagent.domain.runs import StoredMessage
from chagent.domain.sessions import Session, TaskState
from chagent.models.base import Model
from chagent.tools.echo import EchoTool
from chagent.tools.executor import ToolExecutor
from chagent.tools.filesystem import ReadFileTool
from chagent.tools.registry import ToolRegistry


class LocalRuns:
    def __init__(self, sequence):
        self.sequence = sequence

    async def start_model_call(self, run_id, iteration, built):
        self.iteration = iteration
        return uuid4()

    async def save_response(self, run_id, session_id, call_id, message):
        self.sequence += 1
        return StoredMessage(uuid4(), self.sequence, message, run_id)

    async def queue_tool_calls(self, run_id, model_call_id, calls):
        return [uuid4() for call in calls]

    async def call_attempts(self, identities):
        return dict.fromkeys(identities, 1)

    async def start_tool_call(self, run_id, model_call_id, call, *, record_id):
        pass

    async def save_tool_result(self, run_id, session_id, record_id, result, message):
        return await self.save_response(run_id, session_id, record_id, message)


class LocalRunner(AgentRunner):
    async def _response(self, run_id, request):
        turn = self.runs.iteration
        if turn == self.max_turns - 1:
            return AssistantMessage([TextContent("done")], "fake", "test", "test", turn, "stop")
        if self.tools.registry.get("read_file"):
            call = ToolCall(str(turn), "read_file", {"path": "fixture.txt", "offset": turn + 1, "limit": 1})
        else:
            call = ToolCall(str(turn), "echo", {"text": str(turn)})
        return AssistantMessage([call], "fake", "test", "test", turn, "toolUse")


def benchmark(loop, root, turns, previous, *, unified=False, read_files=False):
    now = datetime.now(timezone.utc)
    session = Session(uuid4(), uuid4(), root, "benchmark", now, now)
    registry = ToolRegistry()
    registry.register(ReadFileTool() if read_files else EchoTool())
    model = Model("test", "test", "fake", 200_000, 128)
    records = history(previous)

    async def run():
        builder = BasicContextBuilder()
        runs = LocalRuns(len(records) + 1)
        manager = ContextManager(builder, None, runs, None, policy=CompactionPolicy(enabled=False))
        runner = LocalRunner(model, None, builder, ToolExecutor(registry), None, runs,
                             context_manager=manager, max_turns=turns)
        runner.unified = unified
        run_id = uuid4()
        question = StoredMessage(uuid4(), len(records) + 1, UserMessage("go", 1), run_id)
        state = RunState(run_id, session, [*records, question], TaskState())
        result = await runner._loop(state)
        assert all(not getattr(item.message, "is_error", False) for item in state.history[len(records):])
        assert result.end_reason == "model_stop" and len(state.history) == len(records) + 2 * turns

    loop.run_until_complete(run())
    count = 500 if turns == 1 else (30 if previous == 0 else 5)
    times = repeat(lambda: loop.run_until_complete(run()), number=count, repeat=7)
    print(f"turns={turns}, {len(records)} prior messages: {median(times) * 1000 / count:.3f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unified", action="store_true", help="Use the web runner's prompt and turn guidance")
    parser.add_argument("--read-files", action="store_true", help="Exercise real paged reads instead of echo")
    args = parser.parse_args()
    with TemporaryDirectory() as directory, asyncio.Runner() as runner:
        root = Path(directory).resolve()
        if args.read_files:
            (root / "fixture.txt").write_text("".join(f"line {n}\n" for n in range(7)))
        for turns, previous in ((1, 0), (8, 0), (8, 90)):
            benchmark(runner.get_loop(), root, turns, previous, unified=args.unified, read_files=args.read_files)
