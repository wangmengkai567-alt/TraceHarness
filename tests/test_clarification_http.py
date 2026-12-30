"""Real HTTP and process restart checks; simulated model, no external API calls."""
import json
import tempfile
import unittest
from pathlib import Path

from harness.processes import process_alive
from tests.stage_six_support import AcceptanceServer, disk_events


class ClarificationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "inputs"
        self.source.mkdir()
        self.config = {"model": "test", "base_url": "https://test.invalid/v1", "runs_dir": str(self.root / "records")}

    def cleanup(self, server):
        self.assertTrue(server.cleanup["port_released"])
        self.assertTrue(server.cleanup["process_exited"])
        self.assertFalse(process_alive(server.process.pid))

    def pending(self, server, run_id):
        return server.wait(run_id, lambda snap: snap["status"] == "awaiting_user")

    def test_real_http_answer_refresh_cancel_and_shutdown(self):
        server = AcceptanceServer(self.config, self.root, "clarification")
        with server:
            run_id = server.start_run(self.source)
            pending = self.pending(server, run_id)
            folder = Path(self.config["runs_dir"]) / run_id
            before = disk_events(folder)
            server.client.get("/").raise_for_status()
            self.assertEqual(server.snapshot(run_id)["question"], pending["question"])
            self.assertEqual(before, disk_events(folder))
            path = f"/api/runs/{run_id}/questions/{pending['question']['question_id']}"
            self.assertEqual(server.client.post(path, json={"answer": "CSV"}).status_code, 200)
            self.assertEqual(server.client.post(path, json={"answer": "JSON"}).status_code, 409)
            self.assertEqual(server.wait(run_id)["status"], "unverified")
            self.assertTrue(any(e["type"] == "user_answer_used" for e in disk_events(folder)))
            run_id = server.start_run(self.source)
            pending = self.pending(server, run_id)
            path = f"/api/runs/{run_id}/questions/{pending['question']['question_id']}"
            server.client.post(f"/api/runs/{run_id}/cancel", json={}).raise_for_status()
            self.assertEqual(server.client.post(path, json={"answer": "CSV"}).status_code, 409)
            self.assertEqual(server.wait(run_id)["status"], "cancelled")
            run_id = server.start_run(self.source)
            self.pending(server, run_id)
        self.cleanup(server)
        self.assertEqual(json.loads((Path(self.config["runs_dir"]) / run_id / "result.json").read_text(encoding="utf-8"))["status"], "cancelled")

    def test_hard_restart_marks_waiting_run_interrupted_without_replay(self):
        server = AcceptanceServer(self.config, self.root, "clarification")
        with server:
            run_id = server.start_run(self.source)
            pending = self.pending(server, run_id)
            folder = Path(self.config["runs_dir"]) / run_id
            before = disk_events(folder)
            server.stop(hard=True)
        self.cleanup(server)
        restarted = AcceptanceServer(self.config, self.root, "clarification", port=server.port)
        with restarted:
            snapshot = restarted.snapshot(run_id)
            self.assertEqual(snapshot["status"], "interrupted")
            self.assertIsNone(snapshot["question"])
            path = f"/api/runs/{run_id}/questions/{pending['question']['question_id']}"
            self.assertEqual(restarted.client.post(path, json={"answer": "CSV"}).status_code, 409)
            self.assertEqual(before, disk_events(folder))
        self.cleanup(restarted)
