"""Turn boundaries shared by the interactive runner and task runners."""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from chagent.agent.runner import AgentRunner, RunExecutionError, validated_calls
from chagent.agent.turn_note import turn_note
from chagent.context.builder import BasicContextBuilder
from chagent.context.tokens import HeuristicTokenCounter
from chagent.domain.context import ObservedUsage
from chagent.domain.memories import MemoryPolicy
from chagent.domain.messages import AssistantMessage, ToolCall, UserMessage
from chagent.domain.runs import StoredMessage
from chagent.memory.service import MemoryService
from chagent.models.base import Model


class ResponseTests(unittest.TestCase):
    def test_validate_entire_response_before_dispatch(self):
        a = ToolCall("1", "echo", {})
        b = ToolCall("2", "echo", {})

        def check(reason, calls):
            return validated_calls(AssistantMessage(calls, "fake", "test", "test", 1, reason))

        for reason, calls, outcome in (
            ("length", [a, a], "output_limit"),
            ("error", [a], "model_error"),
            ("aborted", [a], "model_aborted"),
            ("toolUse", [], "model_protocol_error"),
            ("stop", [a], "model_protocol_error"),
            ("toolUse", [a, b, a], "model_protocol_error"),
        ):
            with self.subTest(reason=reason, calls=calls):
                with self.assertRaises(RunExecutionError) as failure:
                    check(reason, calls)
                self.assertEqual(failure.exception.end_reason, outcome)
        self.assertEqual(check("stop", []), [])
        self.assertEqual(check("toolUse", [a, b]), [a, b])


class NoteBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.counter = HeuristicTokenCounter()
        self.builder = BasicContextBuilder(counter=self.counter)
        self.model = Model("test", "test", "fake", 100_000, 128)
        self.runner = AgentRunner(self.model, None, self.builder, None, None, None)
        self.question = StoredMessage(uuid4(), 1, UserMessage("question", 1), uuid4())

    async def test_exact_boundary_with_observed_usage_and_recalled_memory(self):
        built = await self.builder.build([self.question], self.model, [],
                                         observed=ObservedUsage(50, 40, after_sequence=1))
        memory = SimpleNamespace(id=uuid4(), revision=1, scope="user", key="style", content="concise")
        repository = SimpleNamespace(recall=AsyncMock(return_value=[memory]))
        state = SimpleNamespace(session=SimpleNamespace(workspace_id=uuid4()), current_input=self.question)
        service = MemoryService(repository, None, None, self.counter, policy=MemoryPolicy())
        built = await service.enrich(built, uuid4(), self.question.run_id, state=state)
        self.assertGreater(built.snapshot.memory_token_estimate, 0)
        self.assertEqual(built.snapshot.estimate_source, "observed")
        messages = built.request.messages
        before = list(messages)
        note = UserMessage(turn_note(1, self.runner.max_turns), 0)
        exact = self.counter.count([*messages, note])
        with patch.object(self.counter, "count", wraps=self.counter.count) as count:
            with patch.object(self.builder, "input_budget", return_value=exact - 1):
                self.runner._append_turn_note(built, 1)
                self.assertEqual(messages, before)
            with patch.object(self.builder, "input_budget", return_value=exact):
                self.runner._append_turn_note(built, 1)
                self.assertEqual(messages[-1].content, note.content)
            self.assertEqual([len(call.args[0]) for call in count.call_args_list], [1, 1])

    async def test_rejected_last_candidate_cannot_replace_the_accepted_reference(self):
        for additive in (True, False):
            counter = HeuristicTokenCounter()
            counter.additive = additive
            built = await BasicContextBuilder(counter=counter).build([self.question], self.model, [])
            small, large = [SimpleNamespace(id=uuid4(), revision=1, scope="user", key=key, content=text)
                            for key, text in (("small", "short"), ("large", "长" * 1000))]
            repository = SimpleNamespace(recall=AsyncMock(return_value=[small, large]))
            state = SimpleNamespace(session=SimpleNamespace(workspace_id=uuid4()), current_input=self.question)
            service = MemoryService(repository, None, None, counter, policy=MemoryPolicy(max_tokens=300))
            with patch.object(service, "reference", wraps=service.reference) as render:
                enriched = await service.enrich(built, uuid4(), self.question.run_id, state=state)
                self.assertEqual(render.call_count, 2)
            self.assertEqual(enriched.request.messages[1], service.reference([small]))
            self.assertEqual(enriched.snapshot.memory_omitted, 1)
            self.assertEqual(enriched.snapshot.token_estimate, counter.count(enriched.request.messages))

    async def test_foreign_or_nonadditive_costs_require_a_full_count(self):
        for additive in (True, False):
            counter = HeuristicTokenCounter()
            counter.additive = additive
            builder = BasicContextBuilder(counter=counter)
            built = await builder.build([self.question], self.model, [])
            if not additive:
                self.runner.context = builder
            active = self.runner.context.counter
            original = list(built.request.messages)
            with patch.object(active, "count", return_value=1_000_000) as count:
                self.runner._append_turn_note(built, 1)
                self.assertEqual(count.call_args.args[0][:-1], original)
                self.assertEqual(built.request.messages, original)
