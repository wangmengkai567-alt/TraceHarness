"""Session continuation over real HTTP and a hard application restart."""
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from harness.processes import process_alive
from tests.stage_six_support import AcceptanceServer, disk_events


class SessionsHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "inputs"
        self.source.mkdir()
        (self.source / "marker.py").write_bytes(b"from pathlib import Path\nPath('marker').write_text('executed')\n")
        self.config = {"model": "test", "base_url": "https://test.invalid/v1", "runs_dir": str(self.root / "records")}

    def check_cleanup(self, server):
        self.assertTrue(server.cleanup["process_exited"])
        self.assertTrue(server.cleanup["port_released"])
        self.assertFalse(process_alive(server.process.pid))

    def test_hard_restart_does_not_replay_unfinished_command_or_approval(self):
        server = AcceptanceServer(self.config, self.root, "pending")
        with server:
            run_id = server.start_run(self.source)
            waiting = server.wait(run_id, lambda s: s["status"] == "awaiting_approval")
            identifier = waiting["metadata"]["session_id"]
            approval_id = waiting["approval"]["id"]
            folder = Path(self.config["runs_dir"]) / run_id
            before = disk_events(folder)
            server.stop(hard=True)
        self.check_cleanup(server)
        restarted = AcceptanceServer(self.config, self.root, "empty_result", port=server.port)
        with restarted:
            self.assertEqual(restarted.snapshot(run_id)["status"], "interrupted")
            self.assertEqual(restarted.client.get(f"/api/sessions/{identifier}").json()["last_run"]["status"], "interrupted")
            self.assertEqual(restarted.client.post(f"/api/runs/{run_id}/approvals/{approval_id}", json={"decision": "approve"}).status_code, 409)
            payload = {"task": "report last state", "workspace": str(self.source), "session_id": identifier, "request_id": uuid4().hex}
            response = restarted.client.post("/api/runs", json=payload).raise_for_status().json()
            result = restarted.wait(response["run_id"])
            self.assertEqual(result["result"]["tool_calls"], 0)
            self.assertEqual(before, disk_events(folder))
            events = disk_events(Path(self.config["runs_dir"]) / response["run_id"])
            request = next(e["data"]["messages"] for e in events if e["type"] == "model_requested")
            self.assertIn("outcomes unknown", json.dumps(request))
            self.assertFalse(any(m["role"] == "assistant" and m.get("tool_calls") for m in request))
            self.assertFalse((self.source / "marker").exists())
            self.assertFalse((folder / "workspace/marker").exists())
            self.assertFalse(any(e["type"] == "approval_requested" for e in events))
        self.check_cleanup(restarted)

    def test_http_duplicate_and_sessions_survive_application_restart(self):
        server = AcceptanceServer(self.config, self.root, "empty_result")
        with server:
            run_id = server.start_run(self.source)
            result = server.wait(run_id)
            identifier = result["metadata"]["session_id"]
            info = server.client.get(f"/api/sessions/{identifier}").raise_for_status().json()
            self.assertEqual(info["group_count"], 1)
        self.check_cleanup(server)
        restarted = AcceptanceServer(self.config, self.root, "empty_result", port=server.port)
        with restarted:
            self.assertEqual(restarted.client.get(f"/api/sessions/{identifier}").json(), info)
            body = {"task": "continue", "workspace": str(self.source), "session_id": identifier, "request_id": uuid4().hex}
            new_id = restarted.client.post("/api/runs", json=body).raise_for_status().json()["run_id"]
            restarted.wait(new_id)
            self.assertEqual(restarted.client.post("/api/runs", json=body).json()["run_id"], new_id)
            self.assertEqual(restarted.client.get(f"/api/sessions/{identifier}").json()["group_count"], 2)
        self.check_cleanup(restarted)
