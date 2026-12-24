"""M1 quality foundation tests: auto optimistic locking, post-write checks, and surface calibration."""

from pathlib import Path
import tempfile
import unittest

from chagent.config import Settings
from chagent.domain.messages import ToolCall
from chagent.tools.builtin import DEFERRABLE_TOOLS, create_builtin_registry
from chagent.tools.command import ExecCommandTool
from chagent.tools.context import ToolContext
from chagent.tools.executor import ToolExecutor
from chagent.tools.post_write_check import check_written_files
from chagent.tools.processes import ProcessManager
from chagent.tools.tests_runner import summarize_pytest, summarize_unittest


class ServerSideOptimisticLockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.registry = create_builtin_registry(mode="code", versioned_files=True)
        self.executor = ToolExecutor(self.registry)
        self.context = ToolContext(self.workspace)

    async def call(self, name: str, **arguments):
        return await self.executor.execute(ToolCall("c1", name, arguments), context=self.context)

    def test_edit_file_does_not_require_expected_sha256_in_schema(self):
        edit_tool = self.registry.get("edit_file")
        self.assertIsNotNone(edit_tool)
        self.assertNotIn("expected_sha256", edit_tool.parameters["required"])

    async def test_unread_existing_file_cannot_be_overwritten_or_edited(self):
        (self.workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
        write_res = await self.call("write_file", path="app.py", content="x = 2\n", overwrite=True)
        self.assertTrue(write_res.is_error)
        self.assertIn("Read the file first", write_res.content[0].text)

        edit_res = await self.call("edit_file", path="app.py", edits=[{"old_text": "x = 1", "new_text": "x = 2"}])
        self.assertTrue(edit_res.is_error)
        self.assertIn("Read the file first", edit_res.content[0].text)

    async def test_read_then_edit_and_consecutive_edits_work_without_sha256(self):
        (self.workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
        read_res = await self.call("read_file", path="app.py")
        self.assertFalse(read_res.is_error)

        first = await self.call("edit_file", path="app.py", edits=[{"old_text": "x = 1", "new_text": "x = 2"}])
        self.assertFalse(first.is_error, first.content[0].text)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "x = 2\n")

        # Second edit succeeds without re-reading because the first edit updated file_versions.
        second = await self.call("edit_file", path="app.py", edits=[{"old_text": "x = 2", "new_text": "x = 3"}])
        self.assertFalse(second.is_error, second.content[0].text)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "x = 3\n")

    async def test_external_change_is_detected_automatically(self):
        (self.workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
        await self.call("read_file", path="app.py")
        (self.workspace / "app.py").write_text("x = 99\n", encoding="utf-8")

        stale_write = await self.call("write_file", path="app.py", content="x = 2\n", overwrite=True)
        self.assertTrue(stale_write.is_error)
        stale_edit = await self.call("edit_file", path="app.py", edits=[{"old_text": "x = 99", "new_text": "x = 2"}])
        self.assertTrue(stale_edit.is_error)
        self.assertIn("changed since it was read", stale_edit.content[0].text)

    async def test_apply_patch_uses_tracked_versions_and_updates_on_commit(self):
        (self.workspace / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        patch = "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-a = 1\n+a = 10\n b = 2\n"
        unread = await self.call("apply_patch", patch=patch)
        self.assertTrue(unread.is_error)
        self.assertIn("read the file first", unread.content[0].text)

        await self.call("read_file", path="app.py")
        ok = await self.call("apply_patch", patch=patch)
        self.assertFalse(ok.is_error, ok.content[0].text)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "a = 10\nb = 2\n")

        # Subsequent edit works without re-reading.
        follow = await self.call("edit_file", path="app.py", edits=[{"old_text": "b = 2", "new_text": "b = 20"}])
        self.assertFalse(follow.is_error, follow.content[0].text)


class PostWriteStaticCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.executor = ToolExecutor(create_builtin_registry(mode="code"))
        self.context = ToolContext(self.workspace)

    async def call(self, name: str, **arguments):
        return await self.executor.execute(ToolCall("c1", name, arguments), context=self.context)

    async def test_valid_files_have_no_static_check_noise(self):
        res = await self.call("write_file", path="ok.py", content="def add(a, b):\n    return a + b\n")
        self.assertFalse(res.is_error)
        self.assertNotIn("Static check issues", res.content[0].text)
        self.assertNotIn("static_check_issues", res.details)

    async def test_syntax_error_in_python_reported_immediately_on_write_and_edit(self):
        res = await self.call("write_file", path="broken.py", content="def f(:\n    pass\n")
        self.assertFalse(res.is_error)
        self.assertIn("[Static check issues]", res.content[0].text)
        self.assertIn("broken.py:1:", res.content[0].text)
        self.assertIn("SyntaxError", res.content[0].text)
        self.assertTrue(res.details.get("static_check_issues"))

        fixed = await self.call("edit_file", path="broken.py", edits=[{"old_text": "def f(:", "new_text": "def f():"}])
        self.assertFalse(fixed.is_error)
        self.assertNotIn("Static check issues", fixed.content[0].text)

    async def test_json_and_toml_errors_reported_with_location(self):
        bad_json = await self.call("write_file", path="cfg.json", content='{"a": 1,}\n')
        self.assertFalse(bad_json.is_error)
        self.assertIn("JSONDecodeError", bad_json.content[0].text)
        self.assertIn("cfg.json:1:", bad_json.content[0].text)

        bad_toml = await self.call("write_file", path="cfg.toml", content="a = [1, 2\n")
        self.assertFalse(bad_toml.is_error)
        self.assertIn("TOMLDecodeError", bad_toml.content[0].text)

    async def test_apply_patch_triggers_static_check_on_modified_files(self):
        (self.workspace / "mod.py").write_text("x = 1\n", encoding="utf-8")
        patch = "--- a/mod.py\n+++ b/mod.py\n@@ -1,1 +1,1 @@\n-x = 1\n+if True\n"
        res = await self.call("apply_patch", patch=patch)
        self.assertFalse(res.is_error)
        self.assertIn("[Static check issues]", res.content[0].text)
        self.assertIn("SyntaxError", res.content[0].text)

    def test_non_code_files_are_ignored(self):
        (self.workspace / "notes.txt").write_text("{{not json or python", encoding="utf-8")
        self.assertEqual(check_written_files(self.workspace, ["notes.txt"]), [])


class SurfaceAndBudgetCalibrationTests(unittest.TestCase):
    def test_run_tests_and_process_are_not_deferrable(self):
        self.assertNotIn("run_tests", DEFERRABLE_TOOLS)
        self.assertNotIn("process", DEFERRABLE_TOOLS)
        registry = create_builtin_registry(mode="code", allow_host_commands=True,
                                           processes=ProcessManager(), defer_tools=True)
        declared = {tool.name for tool in registry.declarations()}
        self.assertIn("run_tests", declared)
        self.assertIn("process", declared)

    def test_exec_command_timeout_ceiling_supports_120s(self):
        tool = ExecCommandTool()
        self.assertEqual(tool.parameters["properties"]["timeout_ms"]["maximum"], 120_000)

    def test_default_max_turns_raised_to_48(self):
        self.assertEqual(Settings().max_turns, 48)
        self.assertEqual(Settings.from_env({}).max_turns, 48)

    def test_pytest_summary_extracts_location_and_traceback(self):
        sample = (
            "=================================== FAILURES ===================================\n"
            "__________________________ TestCalc.test_divide __________________________\n"
            "tests/test_calc.py:14: in test_divide\n"
            "    assert divide(4, 2) == 3\n"
            "E   assert 2.0 == 3\n"
            "=========================== short test summary info ============================\n"
            "FAILED tests/test_calc.py::TestCalc::test_divide - assert 2.0 == 3\n"
            "1 failed, 2 passed in 0.12s\n"
        )
        counts, failures = summarize_pytest(sample)
        self.assertEqual(counts, {"passed": 2, "failed": 1, "errors": 0})
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["location"], "tests/test_calc.py:14")
        self.assertIn("assert divide(4, 2) == 3", failures[0]["traceback"])

    def test_unittest_summary_extracts_location_and_traceback(self):
        sample = (
            "F\n"
            "======================================================================\n"
            "FAIL: test_best_tier (test_pricing.PricingTests.test_best_tier)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            '  File "tests/test_pricing.py", line 8, in test_best_tier\n'
            "    self.assertEqual(discount_rate(1000), 0.15)\n"
            "AssertionError: 0.05 != 0.15\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 1 test in 0.001s\n\n"
            "FAILED (failures=1)\n"
        )
        counts, failures = summarize_unittest(sample)
        self.assertEqual(counts, {"passed": 0, "failed": 1, "errors": 0})
        self.assertEqual(failures[0]["location"], "tests/test_pricing.py:8")
        self.assertIn("self.assertEqual(discount_rate(1000), 0.15)", failures[0]["traceback"])
