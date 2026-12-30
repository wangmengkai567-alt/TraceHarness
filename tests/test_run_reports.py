"""Run-level checks, usage completeness, and read-only comparisons."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from harness.config import Config
from harness.contracts import ModelError, ModelReply
from harness.reports import compare_runs, recent_runs
from harness.runner import Runner
from harness.verification import validate_checks
from harness.web import APIError, RunManager
from tests.redis_support import session_body
from tests.test_runner import ScriptModel
from tests.test_stage_two import action, plan


CHECK = {"id": "total", "type": "json_value", "path": "report.json", "pointer": "/items/0/a~1b~0", "text": "1"}


class ReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = Path(folder.name)
        self.root = self.workspace / "records"
        self.config = Config(model="unit", base_url="https://example.invalid/v1", runs_dir=str(self.root),
                             memory_db_path=str(self.workspace / "memory.sqlite3"), retry_base_seconds=.001)

    async def run_task(self, *steps, config=None, inputs=None):
        return await Runner(config or self.config, ScriptModel(*steps)).run("goal", self.workspace, input_files=inputs)

    def test_validation(self):
        for patch in ({"path": "../out"}, {"pointer": "without/slash"}, {"pointer": "/a~2"},
                      {"text": "NaN"}, {"text": "{}"}, {"text": "not quoted"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_checks([{**CHECK, **patch}], 10)

    async def test_json_boolean_duplicate_and_missing_are_not_one(self):
        config = replace(self.config, checks=[CHECK], max_verification_attempts=1)
        for document, reason in [('{"items":[{"a/b~":true}]}', "json_value_mismatch"),
                                 ('{"items":[]}', "json_pointer_missing"),
                                 ('{"items":0,"items":[{"a/b~":1}]}', "invalid_json_document")]:
            with self.subTest(reason=reason):
                (self.workspace / "report.json").write_text(document, encoding="utf-8")
                result = await self.run_task(ModelReply("ok"), config=config, inputs=["report.json"])
                self.assertEqual(result["status"], "verification_failed")
                self.assertEqual(result["checks"][0]["error"], reason)

    async def test_attempts_and_run_comparison(self):
        config = replace(self.config, checks=[CHECK])
        result = await self.run_task(ModelReply("first"), action("update_plan", plan(), 1),
            action("write_file", {"path": "report.json", "content": '{"items":[{"a/b~":1.0}]}',
                                  "expected_hash": None}, 2), ModelReply("done"), config=config)
        self.assertTrue(result["verified"])
        self.assertEqual([(row["turn"], row["passed"]) for row in result["verification_history"]],
                         [(1, False), (4, True)])
        self.assertFalse((self.workspace / "report.json").exists())
        other = await self.run_task(ModelReply("done", usage={"total_tokens": 5}))
        report = compare_runs(self.root, result["run_id"], other["run_id"])
        self.assertEqual(report["delta"]["model_calls"], -3)
        self.assertIsNone(report["delta"]["total_tokens"])
        self.assertIn("checks", report["changed_conditions"])
        self.assertEqual(len(recent_runs(self.root)), 2)
        with self.assertRaises(ValueError):
            compare_runs(self.root, "../records", other["run_id"])

    async def test_usage_includes_rejected_response_retry_and_partial_coverage(self):
        call = action("add_integers", {"a": 1, "b": 2}, 1)
        result = await self.run_task(ModelError("temporary", retryable=True),
            replace(call, usage={"total_tokens": 10}), replace(call, usage={"total_tokens": 12}),
            ModelReply("done", usage={"total_tokens": 4}))
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(result["usage"], {"total_tokens": 26})
        self.assertEqual(result["usage_coverage"]["total_tokens"], 3)
        self.assertEqual([(row["turn"], row["attempt"]) for row in result["model_requests"]],
                         [(1, 1), (1, 2), (2, 1), (3, 1)])
        self.assertEqual(result["model_requests"][0]["code"], "temporary")
        self.assertEqual(json.loads((Path(result["run_directory"]) / "result.json").read_text("utf-8")), result)

    async def test_per_task_checks_cannot_override_defaults_and_are_idempotent(self):
        required = {"id": "base", "type": "file_contains", "path": "a.txt", "text": "ok"}
        config = replace(self.config, checks=[required], max_verification_attempts=1)
        manager = RunManager(config, lambda: ScriptModel(ModelReply("done")))
        self.addAsyncCleanup(manager.shutdown)
        body = await session_body(manager, self.workspace, task="goal", checks=[CHECK])
        for check in (required, {"type": "shell", "id": "cmd", "command": "pwd", "timeout_seconds": 2}):
            with self.assertRaisesRegex(APIError, "invalid_task_checks"):
                await manager.start({**body, "checks": [check]})
        started = await manager.start(body)
        await manager.active.job
        result = manager.snapshot(started["run_id"])["result"]
        self.assertEqual([item["id"] for item in result["checks"]], ["base", "total"])
        self.assertEqual(manager.snapshot(started["run_id"])["metadata"]["task_checks"], [CHECK])
        self.assertTrue((await manager.start(body))["duplicate"])
        with self.assertRaisesRegex(APIError, "request_id_conflict"):
            await manager.start({**body, "checks": []})
        self.assertEqual(manager.config.checks, [required])
