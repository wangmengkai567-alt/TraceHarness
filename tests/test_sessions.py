"""Stage 3 checks against the actual local Redis server, including failures and CAS."""
import asyncio
import copy
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import redis.asyncio as redis

from harness.config import Config
from harness.contracts import ModelReply
from harness.sessions import PREFIX, SessionError, Sessions
from harness.web import RunManager, create_app
from harness.workspace import input_names
from harness.files import FileError
from tests.redis_support import admin_client, isolated_redis
from tests.fakes import ScriptModel, action, plan
from tests.stage_six_support import web_client


class SessionDataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(model="test", base_url="https://test.invalid/v1")
        self.sessions = Sessions(self.config)
        self.admin = admin_client(self.config.redis_port)
        self.owned = []

    async def asyncTearDown(self):
        for identifier in self.owned:
            await self.admin.delete(PREFIX + identifier)
        await self.admin.aclose()
        await self.sessions.close()

    async def create(self, store=None):
        doc = await (store or self.sessions).create("project")
        self.owned.append(doc["session_id"])
        return doc["session_id"]

    async def begin(self, identifier, store=None, run_id="20261107001", owner=None):
        return await (store or self.sessions).begin(identifier, "project", run_id, "task", owner or uuid4().hex, uuid4().hex)

    async def test_atomic_group_and_state_and_duplicate_does_not_extend_expiry(self):
        identifier = await self.create()
        await self.begin(identifier)
        messages = [ModelReply(content="fact 73").message()]
        state = {"plan": [], "memory": {"goal": "goal"}}
        doc, duplicate = await self.sessions.update(identifier, "20261107001", messages=messages, group_seq=1, state=state)
        self.assertFalse(duplicate)
        self.assertEqual(doc["state"], state)
        raw = await self.admin.get(PREFIX + identifier)
        again, duplicate = await self.sessions.update(identifier, "20261107001", messages=messages, group_seq=1, state=state)
        self.assertTrue(duplicate)
        self.assertEqual(again, doc)
        self.assertEqual(await self.admin.get(PREFIX + identifier), raw)
        self.assertEqual(again["groups"][0]["session_id"], identifier)

    async def test_partial_group_rejected_without_any_write(self):
        identifier = await self.create()
        await self.begin(identifier)
        raw = await self.admin.get(PREFIX + identifier)
        group = [action("write_file", {"path": "x"}, "write").message()]
        with self.assertRaisesRegex(SessionError, "session_data_corrupt"):
            await self.sessions.update(identifier, "20261107001", messages=group, group_seq=1)
        self.assertEqual(await self.admin.get(PREFIX + identifier), raw)

    async def test_sequence_conflict_wrong_run_and_project(self):
        identifier = await self.create()
        await self.begin(identifier)
        with self.assertRaisesRegex(SessionError, "session_group_sequence"):
            await self.sessions.update(identifier, "20261107001", messages=[ModelReply(content="x").message()], group_seq=2)
        with self.assertRaisesRegex(SessionError, "session_run_mismatch"):
            await self.sessions.update(identifier, "20261107002", status="completed")
        with self.assertRaisesRegex(SessionError, "session_project_mismatch"):
            await self.sessions.begin(identifier, "other", "20261107002", "new", uuid4().hex, uuid4().hex)
        await self.sessions.update(identifier, "20261107001", messages=[ModelReply(content="x").message()], group_seq=1)
        with self.assertRaisesRegex(SessionError, "session_group_conflict"):
            await self.sessions.update(identifier, "20261107001", messages=[ModelReply(content="different").message()], group_seq=1)

    async def test_cas_rejects_racing_update(self):
        identifier = await self.create()
        doc, raw = await self.sessions.load(identifier)
        outcomes = await asyncio.gather(self.sessions.write(raw, copy.deepcopy(doc)), self.sessions.write(raw, copy.deepcopy(doc)), return_exceptions=True)
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertEqual([item.code for item in outcomes if isinstance(item, SessionError)], ["session_update_conflict"])

    async def test_limits_keep_previous_document(self):
        limited = Sessions(replace(self.config, max_session_groups=1, max_session_bytes=4096))
        try:
            identifier = await self.create(limited)
            await self.begin(identifier, limited)
            with self.assertRaisesRegex(SessionError, "session_byte_limit"):
                await limited.update(identifier, "20261107001", messages=[ModelReply(content="x" * 5000).message()], group_seq=1)
            self.assertEqual(len((await limited.load(identifier))[0]["groups"]), 0)
            await limited.update(identifier, "20261107001", messages=[ModelReply(content="x").message()], group_seq=1)
            raw = await self.admin.get(PREFIX + identifier)
            with self.assertRaisesRegex(SessionError, "session_group_limit"):
                await limited.update(identifier, "20261107001", messages=[ModelReply(content="y").message()], group_seq=2)
            self.assertEqual(await self.admin.get(PREFIX + identifier), raw)
        finally:
            await limited.close()

    async def test_expiration_reads_do_not_renew_and_update_does(self):
        limited = Sessions(replace(self.config, session_ttl_seconds=.4))
        try:
            identifier = await self.create(limited)
            ttl1 = await self.admin.pttl(PREFIX + identifier)
            await asyncio.sleep(.1)
            await limited.load(identifier)
            self.assertLess(await self.admin.pttl(PREFIX + identifier), ttl1)
            await self.begin(identifier, limited)
            self.assertGreater(await self.admin.pttl(PREFIX + identifier), 300)
            await asyncio.sleep(.5)
            with self.assertRaisesRegex(SessionError, "session_missing_or_expired"):
                await limited.load(identifier)
        finally:
            await limited.close()

    async def test_corrupt_data_never_recreated(self):
        for mutation in (lambda d: d.update(groups=[{"complete": False}]), lambda d: d.update(last_run={"pending": []}),
                         lambda d: d.update(interruptions=["unknown"]), lambda d: d.update(summary={"version": 99}),
                         lambda d: d.update(revision=True)):
            identifier = await self.create()
            doc, _ = await self.sessions.load(identifier)
            mutation(doc)
            damaged = json.dumps(doc).encode()
            await self.admin.set(PREFIX + identifier, damaged)
            with self.assertRaisesRegex(SessionError, "session_data_corrupt"):
                await self.sessions.load(identifier)
            self.assertEqual(await self.admin.get(PREFIX + identifier), damaged)

    async def test_interrupted_group_remains_notice_not_protocol_history(self):
        identifier = await self.create()
        await self.begin(identifier)
        await self.sessions.update(identifier, "20261107001", pending=[{"call_id": "unknown-write", "name": "write_file", "outcome": "unknown"}])
        doc, history = await self.begin(identifier, run_id="20261107002")
        self.assertEqual(history["last_run"]["status"], "interrupted")
        self.assertEqual(history["groups"], [])
        self.assertEqual(history["interruptions"][0]["pending"][0]["outcome"], "unknown")
        self.assertEqual(doc["last_run"]["pending"], [])

    async def test_unreachable_store_and_missing_credentials_fail_explicitly(self):
        unreachable = Sessions(replace(self.config, redis_port=1))
        try:
            with self.assertRaisesRegex(SessionError, "redis_unavailable"):
                await unreachable.create("project")
            unreachable.password = ""
            with self.assertRaisesRegex(SessionError, "redis_password_missing"):
                await unreachable.create("project")
        finally:
            await unreachable.close()

    async def test_acl_prevents_other_keys_and_server_has_persistence_limits(self):
        with self.assertRaisesRegex(SessionError, "redis_permission_denied"):
            await self.sessions.command("get", "unrelated-project:key")
        settings = await self.admin.config_get("appendonly", "appendfsync", "maxmemory", "maxmemory-policy")
        self.assertEqual(settings["appendonly"], "yes")
        self.assertEqual(settings["appendfsync"], "everysec")
        self.assertEqual(settings["maxmemory-policy"], "noeviction")
        self.assertEqual(settings["maxmemory"], "268435456")

    async def test_redis_credentials_cannot_be_copied_as_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            secrets = root / ".redis"
            secrets.mkdir()
            (secrets / "admin-password").write_bytes(b"private")
            with self.assertRaisesRegex(FileError, "input_file_excluded"):
                input_names(root, [".redis/admin-password"])
            with self.assertRaisesRegex(FileError, "input_file_excluded"):
                input_names(secrets, ["admin-password"])

    async def test_noeviction_rejects_writes_and_keeps_unexpired_session(self):
        port = self.enterContext(isolated_redis())
        sessions = Sessions(replace(self.config, redis_port=port))
        self.addAsyncCleanup(sessions.close)
        admin = await self.enterAsyncContext(admin_client(port))
        async with asyncio.timeout(10):
            while True:
                try:
                    await admin.ping()
                    break
                except redis.ConnectionError:
                    await asyncio.sleep(.1)
        identifier = (await sessions.create("project"))["session_id"]
        raw = await admin.get(PREFIX + identifier)
        await admin.config_set("maxmemory", 1)
        with self.assertRaisesRegex(SessionError, "redis_capacity_exceeded"):
            await sessions.create("another project")
        self.assertEqual(await admin.get(PREFIX + identifier), raw)


class SessionWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.config = Config(model="test", base_url="https://test.invalid/v1", runs_dir=str(self.root / "runs"))
        self.model = ScriptModel(ModelReply(content="done"))
        self.manager = RunManager(self.config, lambda: self.model)
        self.client = await self.enterAsyncContext(web_client(create_app(self.manager)))
        self.identifier = (await self.client.post("/api/sessions", json={"workspace": str(self.workspace)})).json()["session_id"]

    async def asyncTearDown(self):
        await self.manager.shutdown()
        self.tmp.cleanup()

    def body(self, **fields):
        return {"task": "new task", "workspace": str(self.workspace), "session_id": self.identifier, "request_id": uuid4().hex, **fields}

    async def run_model(self, model, **fields):
        self.model = model
        response = await self.client.post("/api/runs", json=self.body(**fields))
        self.assertEqual(response.status_code, 200, response.text)
        await asyncio.wait_for(self.manager.active.job, 10)
        return self.manager.snapshot(response.json()["run_id"])

    async def test_same_session_uses_history_and_new_session_is_isolated(self):
        first = await self.run_model(ScriptModel(ModelReply(content="private code 73819")), task="Remember code 73819")
        second_model = ScriptModel(ModelReply(content="73819"))
        second = await self.run_model(second_model, task="What code?")
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(second["result"]["model_calls"], 1)
        turns = (await self.client.get(f"/api/sessions/{self.identifier}/messages")).json()["turns"]
        self.assertEqual([turn["run_id"] for turn in turns], [first["run_id"], second["run_id"]])
        self.assertEqual(turns[0]["answer"], "private code 73819")
        self.assertNotIn("usage", turns[0])
        doc, _ = await self.manager.sessions.load(self.identifier)
        self.assertEqual([group["group_seq"] for group in doc["groups"]], [1, 2])
        self.assertIn("private code 73819", json.dumps(second_model.requests[0]))
        other = (await self.client.post("/api/sessions", json={"workspace": str(self.workspace)})).json()["session_id"]
        isolated = ScriptModel(ModelReply(content="unknown"))
        await self.run_model(isolated, session_id=other, task="What code?")
        self.assertNotIn("73819", json.dumps(isolated.requests[0]))

    async def test_duplicate_post_returns_original_run_even_after_completion(self):
        payload = self.body()
        responses = await asyncio.gather(self.client.post("/api/runs", json=payload), self.client.post("/api/runs", json=payload))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(responses[0].json()["run_id"], responses[1].json()["run_id"])
        await self.manager.active.job
        replay = await self.client.post("/api/runs", json=payload)
        self.assertEqual(replay.json()["run_id"], responses[0].json()["run_id"])
        self.assertEqual(len(self.model.requests), 1)
        self.assertEqual({p.name for p in self.manager.root.iterdir()}, {".owner.lock", replay.json()["run_id"]})
        conflict = await self.client.post("/api/runs", json={**payload, "task": "different task"})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"], "request_id_conflict")

    async def test_new_goal_rules_and_plan_are_fresh(self):
        (self.workspace / "AGENTS.md").write_bytes(b"old rule")
        first = await self.run_model(ScriptModel(action("update_plan", plan(), "plan"), ModelReply(content="past")), task="old goal")
        (self.workspace / "AGENTS.md").write_bytes(b"new rule")
        model = ScriptModel(ModelReply(content="new"))
        next_run = await self.run_model(model, task="new goal")
        self.assertEqual(next_run["state"]["plan"], [])
        self.assertEqual(next_run["rules"]["content"], "new rule")
        self.assertEqual(first["rules"]["content"], "old rule")
        self.assertIn("Historical run", json.dumps(model.requests[0]))
        self.assertEqual(next_run["result"]["tool_calls"], 0)

    async def test_missing_corrupt_and_redis_failure_do_not_create_runs(self):
        missing = await self.client.post("/api/runs", json=self.body(session_id=uuid4().hex))
        self.assertEqual(missing.status_code, 410)
        self.assertEqual({p.name for p in self.manager.root.iterdir()}, {".owner.lock"})
        await self.manager.sessions.client.aclose()
        self.manager.sessions.client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=.1,
            username="harness", password=os.environ["HARNESS_REDIS_PASSWORD"])
        response = await self.client.post("/api/runs", json=self.body())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "redis_unavailable")
        self.assertEqual({p.name for p in self.manager.root.iterdir()}, {".owner.lock"})

    async def test_partial_write_is_not_replayed_or_injected_as_success(self):
        async def pending_write(call):
            path = self.manager.active.store.directory / "workspace/partial.txt"
            path.write_bytes(b"partial")
            self.manager.active.cancel.set()
            await asyncio.sleep(5)
        from unittest.mock import patch
        with patch("harness.files.FileTools.execute", side_effect=pending_write):
            first = await self.run_model(ScriptModel(action("update_plan", plan(), "plan"),
                action("write_file", {"path": "partial.txt", "content": "partial", "expected_hash": None}, "write")))
        self.assertEqual(first["status"], "cancelled")
        model = ScriptModel(ModelReply(content="unknown outcome"))
        second = await self.run_model(model)
        wire = json.dumps(model.requests[0])
        self.assertIn("outcomes unknown", wire)
        self.assertFalse(any(m["role"] == "assistant" and any(c["id"] == "write" for c in m.get("tool_calls", [])) for m in model.requests[0]))
        self.assertEqual(second["result"]["tool_calls"], 0)
        self.assertFalse((Path(second["result"]["workspace"]) / "partial.txt").exists())

    async def test_redis_failure_after_effect_stops_dispatch_and_retains_unknown_group(self):
        from unittest.mock import patch
        original = self.manager.sessions.update
        async def fail_commit(identifier, run_id, **kwargs):
            if kwargs.get("messages") and any(m.get("tool_call_id") == "write" for m in kwargs["messages"]):
                raise SessionError("redis_unavailable")
            return await original(identifier, run_id, **kwargs)
        model = ScriptModel(action("update_plan", plan(), "plan"), action("write_file", {
            "path": "created.txt", "content": "created", "expected_hash": None}, "write"), ModelReply(content="must not run"))
        with patch.object(self.manager.sessions, "update", side_effect=fail_commit):
            failed = await self.run_model(model)
        self.assertEqual(failed["result"]["reason"], "redis_unavailable")
        self.assertEqual(len(model.requests), 2)
        self.assertTrue((Path(failed["result"]["workspace"]) / "created.txt").exists())
        doc, _ = await self.manager.sessions.load(self.identifier)
        self.assertEqual(len(doc["groups"]), 1)
        self.assertEqual(doc["last_run"]["pending"][0]["call_id"], "write")
        following = ScriptModel(ModelReply(content="unknown prior write"))
        await self.run_model(following)
        self.assertIn("outcomes unknown", json.dumps(following.requests[0]))
