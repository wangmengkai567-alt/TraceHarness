"""Threshold, protocol, budgets, cancellation and actual Redis atomicity checks."""
import asyncio
import copy
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import redis.asyncio as redis

from harness.arithmetic import ArithmeticTools
from harness.compaction import empty_summary, parse_summary
from harness.config import Config
from harness.contracts import ModelError, ModelReply, ToolResult
from harness.runner import Runner
from harness.sessions import PREFIX, SessionError, Sessions
from harness.tokens import TokenCounter
from tests.redis_support import ROOT
from tests.test_compaction import summary_reply
from tests.test_stage_two import action


class EvidenceTools(ArithmeticTools):
    def schemas(self):
        return super().schemas() + [{"type": "function", "function": {
            "name": "observe", "description": "Observe controlled evidence.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]

    async def execute(self, call):
        if call.name == "observe":
            return ToolResult(True, data="EARLY-73 Source: input.csv. " + "ARCHIVE xyz789 data. " * 600)
        return await super().execute(call)


class SummaryModel:
    def __init__(self, tools=4, summary_step=None):
        self.remaining = tools
        self.summary_step = summary_step
        self.requests, self.summaries, self.tool_schemas = [], [], []
        self.entered, self.stopped = asyncio.Event(), asyncio.Event()

    async def complete(self, messages, tools):
        self.requests.append(copy.deepcopy(messages))
        self.tool_schemas.append(copy.deepcopy(tools))
        if messages[0]["content"].startswith("You are compacting"):
            self.summaries.append(json.loads(messages[1]["content"]))
            self.entered.set()
            if self.summary_step:
                return await self.summary_step(self)
            end = self.summaries[-1]["covered_group_seq"]
            return summary_reply(end, text="EARLY-73 Source: input.csv. Historical evidence only.")
        if self.remaining:
            identifier = "observe-" + str(self.remaining)
            self.remaining -= 1
            return action("observe", {}, identifier)
        return ModelReply(content="Answer from EARLY-73, input.csv.", usage={"total_tokens": 9})


class CompactionRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "source"
        self.workspace.mkdir()
        self.config = Config(model="test", base_url="https://test.invalid/v1", max_turns=6,
            runs_dir=str(Path(self.tmp.name) / "runs"), recent_history_turns=1,
            auto_compact_token_limit=5000, retry_base_seconds=.001)

    async def run_model(self, model, config=None, cancel=None, **kwargs):
        return await Runner(config or self.config, model, tools=EvidenceTools()).run(
            "Answer using observed evidence", self.workspace, cancel, **kwargs)

    def events(self, result, kind):
        return [json.loads(line)["data"] for line in (Path(result["run_directory"]) / "events.jsonl")
                .read_text(encoding="utf-8").splitlines() if json.loads(line)["type"] == kind]

    async def test_below_threshold_keeps_older_than_recent_window(self):
        model = SummaryModel(tools=3)
        result = await self.run_model(model, replace(self.config, auto_compact_token_limit=900000))
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(model.summaries)
        last = model.requests[-1]
        self.assertEqual([m["tool_call_id"] for m in last if m["role"] == "tool"],
                         ["observe-3", "observe-2", "observe-1"])
        self.assertEqual(result["summary"], empty_summary())

    async def test_repeated_compaction_preserves_complete_recent_groups_and_reduces_actual_input(self):
        model = SummaryModel()
        result = await self.run_model(model)
        self.assertEqual(result["status"], "unverified")
        updates = self.events(result, "summary_updated")
        self.assertGreaterEqual(len(updates), 2)
        self.assertEqual([u["version"] for u in updates], list(range(1, len(updates) + 1)))
        for update in updates:
            self.assertLess(update["input_chars_after"], update["input_chars_before"])
            self.assertLess(update["input_tokens_after_estimate"], update["input_tokens_before_estimate"])
            self.assertIsNone(update["usage"])
        self.assertEqual(result["model_calls"], len(model.requests))
        self.assertEqual(result["summary_calls"], len(model.summaries))
        self.assertEqual(result["tool_calls"], 4)
        self.assertEqual(result["usage"], {"total_tokens": 9})
        self.assertIn("EARLY-73", json.dumps(model.requests[-1]))
        self.assertTrue(all(s["complete_groups"][-1]["group_seq"] == s["covered_group_seq"] for s in model.summaries))
        for messages in model.requests:
            ids = [c["id"] for m in messages if m["role"] == "assistant" for c in m.get("tool_calls", [])]
            results = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
            self.assertEqual(ids, results)

    async def test_last_model_call_is_not_spent_on_summary(self):
        model = SummaryModel()
        result = await self.run_model(model, replace(self.config, max_model_calls=3))
        self.assertEqual(result["reason"], "summary_model_call_reserve")
        self.assertEqual(result["summary_calls"], 0)
        self.assertEqual(len(model.requests), 2)

    async def test_retry_cannot_spend_last_answer_call(self):
        async def temporary(_):
            raise ModelError("temporary", retryable=True, usage={"total_tokens": 4})
        model = SummaryModel(summary_step=temporary)
        result = await self.run_model(model, replace(self.config, max_model_calls=4))
        self.assertEqual(result["reason"], "summary_model_call_reserve")
        self.assertEqual((result["model_calls"], result["summary_calls"]), (3, 1))
        self.assertEqual(result["usage"], {"total_tokens": 4})
        self.assertEqual(result["summary"], empty_summary())

    async def test_invalid_or_tool_summary_stops_without_dispatch(self):
        for reply in (ModelReply(content="invalid json"), summary_reply(99), action("observe", {}, "injected")):
            async def bad(_, reply=reply):
                return reply
            model = SummaryModel(summary_step=bad)
            result = await self.run_model(model)
            self.assertEqual(result["reason"], "summary_invalid_response")
            self.assertEqual(result["tool_calls"], 2)
            self.assertEqual(result["summary"], empty_summary())
            self.assertFalse(self.events(result, "summary_updated"))

    async def test_cancel_and_timeout_leave_coverage_unchanged(self):
        async def wait(model):
            try:
                await asyncio.sleep(20)
            finally:
                model.stopped.set()
        for mode in ("cancel", "timeout"):
            with self.subTest(mode=mode):
                model, cancel = SummaryModel(summary_step=wait), asyncio.Event()
                config = replace(self.config, request_timeout_seconds=.05) if mode == "timeout" else self.config
                job = asyncio.create_task(self.run_model(model, config, cancel))
                await asyncio.wait_for(model.entered.wait(), 15)
                if mode == "cancel":
                    cancel.set()
                result = await asyncio.wait_for(job, 5)
                self.assertEqual(result["reason"], "user_cancelled" if mode == "cancel" else "summary_request_timeout")
                self.assertTrue(model.stopped.is_set())
                self.assertEqual(result["summary"], empty_summary())
                self.assertTrue(self.events(result, "summary_failed"))

    async def test_summary_cannot_claim_checks_or_override_latest_user_by_message_role(self):
        model = SummaryModel(tools=3)
        result = await self.run_model(model)
        self.assertEqual(result["status"], "unverified")
        last = model.requests[-1]
        index = next(i for i, m in enumerate(last) if "Historical cumulative summary" in (m.get("content") or ""))
        self.assertEqual(last[index]["role"], "user")
        self.assertGreater(next(i for i, m in enumerate(last) if m.get("content") == "Answer using observed evidence"), index)

    async def test_tokenizer_failure_has_no_alternate_counting_path(self):
        model = SummaryModel()
        result = await self.run_model(model, replace(self.config, tokenizer_encoding="invalid-encoding"))
        self.assertEqual(result["reason"], "tokenizer_unavailable")
        self.assertFalse(model.requests)

    async def session_seed(self):
        sessions = Sessions(self.config)
        admin = redis.Redis(host="127.0.0.1", port=self.config.redis_port, username="admin",
            password=(ROOT / ".redis/admin-password").read_text().strip())
        identifier = (await sessions.create(os.path.normcase(str(self.workspace.resolve()))))["session_id"]
        async def cleanup():
            await admin.delete(PREFIX + identifier)
            await admin.aclose()
            await sessions.close()
        self.addAsyncCleanup(cleanup)
        await sessions.begin(identifier, os.path.normcase(str(self.workspace.resolve())), "20200101001", "past task", "old-owner", uuid4().hex)
        for seq in range(1, 3):
            await sessions.update(identifier, "20200101001", messages=[ModelReply(
                content="EARLY-73 input.csv. " + "ARCHIVE xyz789 data. " * 600).message()], group_seq=seq)
        await sessions.update(identifier, "20200101001", status="unverified")
        return sessions, identifier

    async def test_new_runs_use_committed_summary_and_keep_original_history(self):
        sessions, identifier = await self.session_seed()
        first = await self.run_model(SummaryModel(tools=0), sessions=sessions, session_id=identifier,
                                     session_owner="owner", request_id=uuid4().hex)
        self.assertEqual(first["status"], "unverified")
        self.assertEqual(first["summary"]["version"], 1)
        self.assertEqual((first["model_calls"], first["summary_calls"]), (2, 1))
        doc, _ = await sessions.load(identifier)
        original_groups = copy.deepcopy(doc["groups"])
        second_model = SummaryModel(tools=0)
        second = await self.run_model(second_model, sessions=sessions, session_id=identifier,
                                      session_owner="owner", request_id=uuid4().hex)
        self.assertEqual(second["status"], "unverified")
        doc, _ = await sessions.load(identifier)
        self.assertEqual(doc["groups"][:len(original_groups)], original_groups)
        self.assertGreaterEqual(doc["summary"]["version"], 2)
        self.assertIn("EARLY-73", json.dumps(second_model.requests[-1]))
        self.assertEqual(second["tool_calls"], 0)

    async def test_redis_summary_failure_stops_instead_of_using_old_summary(self):
        sessions, identifier = await self.session_seed()
        model = SummaryModel(tools=1)
        before, _ = await sessions.load(identifier)
        with patch.object(sessions, "save_summary", side_effect=SessionError("redis_unavailable")):
            result = await self.run_model(model, sessions=sessions, session_id=identifier,
                                          session_owner="owner", request_id=uuid4().hex)
        self.assertEqual(result["reason"], "redis_unavailable")
        self.assertEqual((result["tool_calls"], result["summary_calls"]), (0, 1))
        self.assertEqual(len(model.requests), 1)
        doc, _ = await sessions.load(identifier)
        self.assertEqual(doc["summary"], before["summary"])
        self.assertEqual(doc["groups"], before["groups"])

    async def test_summary_token_exhaustion_counts_usage_and_stops(self):
        async def truncated(_):
            return ModelReply(content="partial", finish_reason="length", usage={"total_tokens": 12})
        result = await self.run_model(SummaryModel(summary_step=truncated))
        self.assertEqual((result["status"], result["reason"]), ("budget_exceeded", "summary_completion_token_limit"))
        self.assertEqual(result["usage"], {"total_tokens": 12})
        self.assertEqual(result["summary"], empty_summary())

    async def test_summary_request_over_hard_input_cap_stops_before_call(self):
        sessions, identifier = await self.session_seed()
        model = SummaryModel(tools=0)
        result = await self.run_model(model, replace(self.config, max_input_chars=10000),
            sessions=sessions, session_id=identifier, session_owner="owner", request_id=uuid4().hex)
        self.assertEqual(result["reason"], "summary_input_char_limit")
        self.assertEqual((result["model_calls"], result["summary_calls"]), (0, 0))
        self.assertFalse(model.requests)
        self.assertEqual((await sessions.load(identifier))[0]["summary"], empty_summary())

    async def test_oversized_retained_context_does_not_commit_candidate(self):
        sessions, identifier = await self.session_seed()
        model = SummaryModel(tools=0)
        result = await self.run_model(model, replace(self.config, max_input_chars=17000),
            sessions=sessions, session_id=identifier, session_owner="owner", request_id=uuid4().hex)
        self.assertEqual(result["reason"], "summary_input_still_exceeded")
        self.assertEqual((result["model_calls"], result["summary_calls"]), (1, 1))
        self.assertEqual((await sessions.load(identifier))[0]["summary"], empty_summary())


class TokenBudgetTests(unittest.TestCase):
    def test_threshold_is_token_based_and_clamped_to_model_window(self):
        default = Config(model="test", base_url="https://test.invalid/v1")
        self.assertEqual(default.compaction_threshold(), 128000)
        config = replace(default, model_context_window=10000, auto_compact_token_limit=9500)
        config.validate()
        self.assertEqual(config.compaction_threshold(), 7000)
        self.assertEqual(replace(config, auto_compact_token_limit=None).compaction_threshold(), 7000)
        self.assertEqual(replace(config, auto_compact_token_limit=4000).compaction_threshold(), 4000)
        counter = TokenCounter("o200k_base")
        messages = [{"role": "user", "content": "你好，世界" * 20}]
        schemas = [{"type": "function", "function": {"name": "example", "description": "工具声明"}}]
        self.assertGreater(counter.count(messages, schemas), counter.count(messages, []))
        self.assertNotEqual(counter.count(messages, []), len(json.dumps(messages, ensure_ascii=False)))
        for kwargs in ({"auto_compact_token_limit": True}, {"auto_compact_token_limit": 0},
                       {"model_context_window": 0}, {"tokenizer_encoding": ""}, {"max_summary_chars": False}):
            with self.assertRaises(ValueError):
                replace(config, **kwargs).validate()


class RedisSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(model="test", base_url="https://test.invalid/v1")
        self.sessions = Sessions(self.config)
        self.admin = redis.Redis(host="127.0.0.1", port=self.config.redis_port, username="admin",
            password=(ROOT / ".redis/admin-password").read_text().strip())
        self.identifier = (await self.sessions.create("project"))["session_id"]
        await self.sessions.begin(self.identifier, "project", "20200101001", "task", "owner", uuid4().hex)
        for seq in range(1, 4):
            await self.sessions.update(self.identifier, "20200101001", messages=[ModelReply(content="fact" + str(seq)).message()], group_seq=seq)

    async def asyncTearDown(self):
        await self.admin.delete(PREFIX + self.identifier)
        await self.admin.aclose()
        await self.sessions.close()

    async def test_atomic_summary_commit_preserves_all_original_groups_and_is_loadable(self):
        before, _ = await self.sessions.load(self.identifier)
        summary = parse_summary(summary_reply(2), empty_summary(), 2, 2000)
        doc = await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), summary, 3)
        loaded, _ = await self.sessions.load(self.identifier)
        self.assertEqual(loaded["summary"], summary)
        self.assertEqual(loaded["groups"], before["groups"])
        self.assertEqual(doc, loaded)
        self.assertEqual(doc["revision"], before["revision"] + 1)
        with self.assertRaisesRegex(SessionError, "session_summary_conflict"):
            await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), summary, 3)

    async def test_invalid_coverage_and_failed_cas_keep_exact_previous_document(self):
        raw = await self.admin.get(PREFIX + self.identifier)
        bad = {"version": 1, "covered_group_seq": 99, "text": '{"items":[]}'}
        with self.assertRaisesRegex(SessionError, "session_summary_invalid"):
            await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), bad, 3)
        self.assertEqual(await self.admin.get(PREFIX + self.identifier), raw)
        summary = parse_summary(summary_reply(2), empty_summary(), 2, 2000)
        original = self.sessions.command
        async def reject(name, *args, **kwargs):
            if name == "eval":
                return 0
            return await original(name, *args, **kwargs)
        with patch.object(self.sessions, "command", side_effect=reject):
            with self.assertRaisesRegex(SessionError, "session_update_conflict"):
                await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), summary, 3)
        self.assertEqual(await self.admin.get(PREFIX + self.identifier), raw)

    async def test_unknown_pending_and_terminal_run_cannot_commit_summary(self):
        summary = parse_summary(summary_reply(2), empty_summary(), 2, 2000)
        await self.sessions.update(self.identifier, "20200101001", pending=[{"call_id": "x", "name": "write_file", "outcome": "unknown"}])
        with self.assertRaisesRegex(SessionError, "session_run_not_active"):
            await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), summary, 3)
        await self.sessions.update(self.identifier, "20200101001", pending=[], status="unverified")
        with self.assertRaisesRegex(SessionError, "session_run_not_active"):
            await self.sessions.save_summary(self.identifier, "20200101001", empty_summary(), summary, 3)


if __name__ == "__main__":
    unittest.main()
