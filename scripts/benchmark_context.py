"""Offline context microbenchmarks. Run with PYTHONPATH=src python scripts/benchmark_context.py."""

import asyncio
from statistics import median
from timeit import repeat
from uuid import UUID

from chagent.context.builder import BasicContextBuilder
from chagent.context.projection import ProjectionCache
from chagent.context.truncate import truncate_middle
from chagent.domain.context import ContextPolicy
from chagent.domain.messages import AssistantMessage, TextContent, UserMessage
from chagent.domain.runs import StoredMessage
from chagent.models.base import Model


def history(turns: int) -> list[StoredMessage]:
    records = []
    for index in range(turns):
        seq = 2 * index + 1
        run = UUID(int=index + 1)
        user = UserMessage(f"问题 {index} " + "字" * 180, seq)
        reply = AssistantMessage([TextContent(f"回答 {index} " + "字" * 180)],
                                 "fake", "test", "test", seq + 1, "stop")
        records.append(StoredMessage(UUID(int=seq), seq, user, run))
        records.append(StoredMessage(UUID(int=seq + 1), seq + 1, reply, run))
    return records


def measure(label, operation, iterations):
    operation()
    samples = repeat(operation, repeat=7, number=iterations)
    print(f"{label:28} {median(samples) * 1000 / iterations:8.3f} ms")


def benchmark_build(loop, turns):
    records = history(turns)
    model = Model("test", "test", "fake", 1_000_000, 128)
    builder = BasicContextBuilder(policy=ContextPolicy(max_history_messages=len(records)))

    def build(cache):
        return loop.run_until_complete(builder.build(
            records, model, [], cache=cache, current_run_id=records[-1].run_id,
        ))

    cache = ProjectionCache()
    cold = build(None)
    assert cold.snapshot.message_count == len(records) + 1
    assert cold == build(cache)
    iterations = max(2, 200 // turns)
    measure(f"{len(records)} messages, cold", lambda: build(None), iterations)
    measure(f"{len(records)} messages, warm", lambda: build(cache), iterations)


if __name__ == "__main__":
    with asyncio.Runner() as runner:
        for turns in (10, 100, 500):
            benchmark_build(runner.get_loop(), turns)
    ascii_text = "a" * 1_000_000
    mixed_text = "中文ab" * 250_000
    measure("1M ASCII characters", lambda: truncate_middle(ascii_text, 2048), 10)
    measure("1M mixed characters", lambda: truncate_middle(mixed_text, 2048), 10)
