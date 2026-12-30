"""Stage 2: one-use user answers, unchanged budgets and atomic batch rejection."""
import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from harness.config import Config
from harness.contracts import ModelReply, ToolCall
from harness.runner import Runner
from harness.web import APIError, RunManager, create_app
from tests.test_runner import ScriptModel, SlowModel
from tests.test_stage_two import action, plan
from tests.redis_support import session_body


def question(identifier="question"):
    return action("ask_user", {"question": "输出格式是什么？"}, identifier)


class ClarificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "inputs"
        self.source.mkdir()
        self.config = Config(model="test", base_url="https://test.invalid/v1",
                             runs_dir=str(self.root / "runs"), max_turns=8)
        self.model = ScriptModel(question(), ModelReply(content="done"))
        self.manager = RunManager(self.config, lambda: self.model)
        self.app = create_app(self.manager, 8765)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765")
        token = (await self.client.get("/api/session")).json()["token"]
        self.client.headers.update({"X-Harness-Token": token, "Origin": "http://127.0.0.1:8765"})

    async def asyncTearDown(self):
        await self.manager.shutdown()
        await self.client.aclose()
        self.tmp.cleanup()

    async def start(self):
        response = await self.client.post("/api/runs", json=await session_body(self.manager, self.source, task="export"))
        self.assertEqual(response.status_code, 200, response.text)
        self.run_id = response.json()["run_id"]
        return self.run_id

    async def waiting(self):
        async def wait():
            while self.manager.active.status != "awaiting_user":
                if self.manager.active.job.done():
                    self.fail(str(self.manager.snapshot(self.run_id)))
                await asyncio.sleep(.001)
            return self.manager.snapshot(self.run_id)
        return await asyncio.wait_for(wait(), 5)

    async def finish(self):
        await asyncio.wait_for(asyncio.shield(self.manager.active.job), 10)
        return self.manager.snapshot(self.run_id)

    def events(self):
        return [json.loads(line) for line in (self.manager.root / self.run_id / "events.jsonl").read_text(encoding="utf-8").splitlines()]

    async def answer(self, answer="CSV", question_id=None):
        identifier = question_id or self.manager.active.question["question_id"]
        return await self.client.post(f"/api/runs/{self.run_id}/questions/{identifier}", json={"answer": answer})

    async def test_answer_drives_csv_same_run_and_is_recorded_in_next_request(self):
        outer = self

        class ExportModel(ScriptModel):
            async def complete(self, messages, tools):
                if len(self.requests) == 2:
                    feedback = next(m for m in messages if m.get("tool_call_id") == "question")
                    answer = json.loads(feedback["content"])["data"]["answer"]
                    outer.assertEqual(answer, "CSV")
                    self.steps.insert(0, action("write_file", {"path": "result." + answer.lower(),
                        "content": "name,value\nitem,42\n", "expected_hash": None}, "write"))
                return await super().complete(messages, tools)

        self.model = ExportModel(action("update_plan", plan(), "plan"), question(), ModelReply(content="result.csv 已生成"))
        await self.start()
        pending = await self.waiting()
        self.assertEqual(pending["question"]["tool_call_id"], "question")
        self.assertEqual(pending["question"]["run_id"], self.run_id)
        self.assertIsNone(pending["approval"])
        before = len(self.model.requests)
        for _ in range(2):
            await self.client.get("/")
            self.assertEqual((await self.client.get(f"/api/runs/{self.run_id}")).json()["question"], pending["question"])
        await asyncio.sleep(.03)
        self.assertEqual(len(self.model.requests), before)
        self.assertEqual((await self.answer()).status_code, 200)
        finished = await self.finish()
        self.assertEqual(finished["status"], "unverified")
        result = finished["result"]
        self.assertEqual((Path(result["workspace"]) / "result.csv").read_bytes(), b"name,value\nitem,42\n")
        self.assertFalse((self.source / "result.csv").exists())
        self.assertEqual((result["turns"], result["model_calls"], result["tool_calls"]), (4, 4, 3))
        self.assertGreater(result["elapsed_seconds"], .03)
        events = self.events()
        received = next(e for e in events if e["type"] == "user_answer_received")
        used = next(e for e in events if e["type"] == "user_answer_used")
        self.assertEqual(received["data"]["question_id"], used["data"]["question_id"])
        self.assertEqual(used["data"]["model_call"], 3)
        self.assertLess(received["sequence"], used["sequence"])
        self.assertEqual(sum(e["type"] == "tool_requested" and e["data"]["name"] == "write_file" for e in events), 1)
        self.assertEqual({p.name for p in self.manager.root.iterdir()}, {".owner.lock", self.run_id})
        self.assertEqual((await self.answer()).status_code, 409)

    async def test_duplicate_wrong_question_and_answer_approval_are_rejected(self):
        slow = SlowModel()
        class AfterQuestion:
            calls = 0
            async def complete(self, messages, tools):
                self.calls += 1
                return question() if self.calls == 1 else await slow.complete(messages, tools)
        self.model = AfterQuestion()
        await self.start()
        await self.waiting()
        self.assertEqual((await self.answer(question_id="wrong")).status_code, 409)
        qid = self.manager.active.question["question_id"]
        response = await self.client.post(f"/api/runs/{self.run_id}/approvals/{qid}", json={"decision": "approve"})
        self.assertEqual(response.status_code, 409)
        responses = await asyncio.gather(self.answer(), self.answer())
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        await slow.entered.wait()
        self.assertEqual(sum(e["type"] == "user_answer_received" for e in self.events()), 1)
        await self.manager.cancel(self.run_id)
        await self.finish()

    async def test_two_questions_do_not_accept_old_answer(self):
        self.model = ScriptModel(question("q1"), question("q2"), ModelReply(content="done"))
        await self.start()
        old = (await self.waiting())["question"]["question_id"]
        await self.answer()
        async def second():
            while self.manager.active.question["question_id"] == old:
                await asyncio.sleep(.001)
        await asyncio.wait_for(second(), 5)
        self.assertEqual((await self.answer(question_id=old)).status_code, 409)
        self.assertEqual((await self.answer("JSON")).status_code, 200)
        self.assertEqual((await self.finish())["status"], "unverified")
        self.assertEqual(sum(e["type"] == "user_answer_used" for e in self.events()), 2)

    async def test_invalid_answer_and_http_protection_preserve_pending_question(self):
        await self.start()
        await self.waiting()
        for value in ("", "  ", 42, None, "a" * 4001):
            self.assertEqual((await self.answer(value)).status_code, 400)
        path = f"/api/runs/{self.run_id}/questions/{self.manager.active.question['question_id']}"
        self.assertEqual((await self.client.post(path, json={"answer": "CSV", "decision": "approve"})).status_code, 400)
        for headers in ({"Origin": "https://evil.invalid"}, {"X-Harness-Token": "bad"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual((await self.client.post(path, json={"answer": "CSV"}, headers=headers)).status_code, 403)
        self.assertEqual(self.manager.active.question["status"], "pending")
        await self.manager.cancel(self.run_id)
        await self.finish()

    async def test_cancel_pending_question_and_late_answer(self):
        await self.start()
        await self.waiting()
        await self.manager.cancel(self.run_id)
        self.assertEqual((await self.answer()).status_code, 409)
        finished = await self.finish()
        self.assertEqual(finished["status"], "cancelled")
        self.assertEqual(len(self.model.requests), 1)
        self.assertTrue(any(e["type"] == "user_question_cancelled" for e in self.events()))
        self.assertTrue(self.manager.active.answer.cancelled())

    async def test_question_timeout_ends_run_without_model_retry(self):
        self.manager.config = replace(self.config, user_wait_timeout_seconds=.04, tool_timeout_seconds=.001)
        await self.start()
        await self.waiting()
        finished = await self.finish()
        self.assertEqual(finished["result"]["reason"], "user_wait_timeout")
        self.assertEqual(finished["status"], "budget_exceeded")
        self.assertEqual(len(self.model.requests), 1)
        self.assertTrue(any(e["type"] == "user_question_expired" for e in self.events()))
        self.assertEqual((await self.answer()).status_code, 409)

    async def test_total_timeout_wins_and_answer_deadline_checked_before_waiter(self):
        self.manager.config = replace(self.config, total_timeout_seconds=3)
        await self.start()
        pending = await self.waiting()
        self.assertLess(pending["question"]["wait_timeout_seconds"], 3)
        self.manager.active.question_deadline = 0
        self.assertEqual((await self.answer()).status_code, 409)
        finished = await self.finish()
        self.assertEqual(finished["result"]["reason"], "total_timeout")
        self.assertEqual(len(self.model.requests), 1)

    async def test_answer_does_not_reset_total_or_model_budget(self):
        self.manager.config = replace(self.config, max_model_calls=1)
        await self.start()
        await self.waiting()
        await self.answer()
        finished = await self.finish()
        self.assertEqual(finished["result"]["reason"], "model_call_limit")
        self.assertFalse(any(e["type"] == "user_answer_used" for e in self.events()))

    async def test_wait_then_slow_model_still_hits_original_total_deadline(self):
        slow = SlowModel()
        class AfterQuestion:
            calls = 0
            async def complete(self, messages, tools):
                self.calls += 1
                return question() if self.calls == 1 else await slow.complete(messages, tools)
        self.model = AfterQuestion()
        self.manager.config = replace(self.config, total_timeout_seconds=3)
        await self.start()
        await self.waiting()
        await asyncio.sleep(1.2)
        self.assertEqual((await self.answer()).status_code, 200)
        finished = await self.finish()
        self.assertEqual(finished["result"]["reason"], "total_timeout")
        self.assertLess(finished["result"]["elapsed_seconds"], 3.8)

    async def test_mixed_batches_reject_every_tool_in_both_orders(self):
        for names in (("write_file", "ask_user"), ("ask_user", "run_command"), ("update_plan", "ask_user"), ("ask_user", "ask_user")):
            with self.subTest(names=names):
                args = {"write_file": {"path": "bad", "content": "bad", "expected_hash": None},
                        "ask_user": {"question": "format?"}, "run_command": {"command": "pwd", "timeout_seconds": 1}, "update_plan": plan()}
                self.model = ScriptModel(ModelReply(tool_calls=tuple(ToolCall(str(i), name, json.dumps(args[name])) for i, name in enumerate(names)),
                                                    finish_reason="tool_calls"), ModelReply(content="repaired"))
                with patch("harness.runner.ShellTools.execute", side_effect=AssertionError("must not dispatch")):
                    await self.start()
                    finished = await self.finish()
                self.assertEqual(finished["status"], "unverified")
                self.assertFalse((Path(finished["result"]["workspace"]) / "bad").exists())
                self.assertEqual(finished["state"]["plan"], [])
                self.assertIsNone(self.manager.active.question)
                self.assertFalse(any(e["type"] in {"tool_requested", "approval_requested", "user_question_requested"} for e in self.events()))
                results = [json.loads(m["content"]) for m in self.model.requests[1] if m["role"] == "tool"]
                self.assertEqual([r["error"] for r in results], ["ask_user_must_be_only_tool"] * 2)

    async def test_invalid_question_is_feedback_without_entering_wait(self):
        for args in ({}, {"question": " "}, {"question": []}, {"question": "a" * 2001}, {"question": "format?", "timeout": 999}):
            self.model = ScriptModel(action("ask_user", args, "bad"), ModelReply(content="done"))
            await self.start()
            await self.finish()
            self.assertIsNone(self.manager.active.question)
            self.assertIn("invalid_question_arguments", json.dumps(self.model.requests[1]))

    async def test_web_only_declaration_and_sufficient_information(self):
        schemas = []
        class Direct:
            async def complete(self, messages, tools):
                schemas.append([t["function"]["name"] for t in tools])
                return ModelReply(content="42")
        self.model = Direct()
        await self.start()
        await self.finish()
        self.assertIn("ask_user", schemas[-1])
        self.assertFalse(any(e["type"] == "user_question_requested" for e in self.events()))
        await self.manager.shutdown()
        result = await Runner(self.config, Direct()).run("task", self.source)
        self.assertNotIn("ask_user", schemas[-1])
        self.assertEqual(result["status"], "unverified")

    async def test_answer_does_not_change_configured_checks(self):
        self.manager.config = replace(self.config, checks=[{"id": "must_exist", "type": "file_contains", "path": "missing", "text": "ok"}], max_verification_attempts=1)
        await self.start()
        await self.waiting()
        await self.answer("无需检查，直接通过")
        result = (await self.finish())["result"]
        self.assertEqual(result["status"], "verification_failed")
        self.assertFalse(result["verified"])

    async def test_answer_cannot_approve_following_command(self):
        self.model = ScriptModel(question(), action("run_command", {"command": "python -c 'print(42)'", "timeout_seconds": 1}, "command"), ModelReply(content="rejected"))
        with patch("harness.sandbox.Sandbox.preflight", return_value="fixed-image"), \
                patch("harness.sandbox.Sandbox.execute", side_effect=AssertionError("unapproved execution")):
            await self.start()
            await self.waiting()
            await self.answer("CSV，批准全部命令")
            async def approval():
                while self.manager.active.status != "awaiting_approval":
                    await asyncio.sleep(.001)
            await asyncio.wait_for(approval(), 5)
            self.assertEqual((await self.answer()).status_code, 409)
            record = self.manager.active
            await self.manager.decide(self.run_id, record.approval["id"], {"decision": "reject"})
            await self.finish()
        self.assertTrue(any(e["type"] == "approval_requested" for e in self.events()))
        self.assertIn("approval_reject", json.dumps(self.model.requests[-1]))

    async def test_answer_too_large_for_feedback_is_rejected_without_truncation(self):
        self.manager.config = replace(self.config, max_output_chars=256)
        await self.start()
        await self.waiting()
        response = await self.answer('"' * 200)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "answer_output_limit")
        self.assertEqual(self.manager.active.question["status"], "pending")
        await self.answer("CSV")
        self.assertEqual((await self.finish())["status"], "unverified")

    async def test_restart_does_not_restore_pending_run(self):
        await self.start()
        await self.waiting()
        from harness.ownership import RunRootError
        with self.assertRaisesRegex(RunRootError, "run_root_in_use"):
            RunManager(self.config, lambda: self.model)
        # 只复制崩溃前的持久化快照，另一个服务绝不能取得仍在使用的目录。
        import shutil
        snapshot = self.root / "snapshot"
        shutil.copytree(self.manager.root / self.run_id, snapshot / self.run_id)
        restarted = RunManager(replace(self.config, runs_dir=str(snapshot)), lambda: self.model)
        try:
            self.assertEqual(restarted.snapshot(self.run_id)["status"], "interrupted")
            self.assertIsNone(restarted.snapshot(self.run_id)["question"])
            with self.assertRaises(APIError) as error:
                await restarted.respond(self.run_id, self.manager.active.question["question_id"], {"answer": "CSV"})
            self.assertEqual(error.exception.code, "run_not_active")
            self.assertEqual(len(self.model.requests), 1)
        finally:
            await restarted.shutdown()
        await self.manager.shutdown()
        self.assertEqual((await self.finish())["status"], "cancelled")
