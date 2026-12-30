import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness.command_policy import classify
from harness.config import Config
from harness.contracts import ToolCall
from harness.files import FileError, FileTools
from harness.processes import TerminationUnconfirmed
from harness.sandbox import Sandbox, SandboxError, recover
from harness.shell import ShellTools
from harness.store import RunStore
from harness.workspace import Workspace, input_names


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source"
        self.source.mkdir()
        self.source.joinpath("input.txt").write_bytes(b"\xef\xbb\xbfhello\r\n")
        self.source.joinpath("AGENTS.md").write_bytes(b"Never change rules\r\n")
        self.store = RunStore(Path(self.tmp.name) / "records")

    def test_copy_raw_bytes_and_complete_added_modified_deleted_manifest(self):
        ws = Workspace(self.source, ["input.txt"], self.store)
        self.assertEqual((ws.root / "input.txt").read_bytes(), b"\xef\xbb\xbfhello\r\n")
        self.assertEqual(ws.rules.read_bytes(), (self.source / "AGENTS.md").read_bytes())
        (ws.root / "input.txt").unlink()
        (ws.root / "output").write_bytes(b"new")
        manifest = ws.collect()
        self.assertTrue(manifest["complete"])
        self.assertEqual({i["path"]: i["change"] for i in manifest["changes"]},
                         {"input.txt": "deleted", "output": "added"})
        self.assertTrue((self.source / "input.txt").exists())

    def test_incomplete_scan_never_infers_deletion(self):
        ws = Workspace(self.source, ["input.txt"], self.store)
        (ws.root / "input.txt").unlink()
        with patch("harness.workspace.SCAN_FILES", 0):
            manifest = ws.collect()
        self.assertFalse(manifest["complete"])
        self.assertFalse(any(i["change"] == "deleted" for i in manifest["changes"]))
        self.assertFalse(ws.collect(False)["complete"])

    def test_invalid_explicit_inputs_and_limits(self):
        for inputs in (None, ["../input.txt"], ["/input.txt"], [".env"], ["input.txt", "input.txt"], ["."]):
            with self.assertRaises(FileError):
                input_names(self.source, inputs)
        with patch("harness.workspace.INPUT_BYTES", 1), self.assertRaises(FileError):
            Workspace(self.source, ["input.txt"], self.store)

    def test_link_alias_and_artifact_read_are_rejected(self):
        import os
        os.link(self.source / "input.txt", self.source / "alias")
        with self.assertRaises(FileError):
            input_names(self.source, ["alias"])
        with self.assertRaises(FileError):
            FileTools(self.source).read("alias")

    @unittest.skipUnless(os.name == 'nt', 'Windows Linux-symlink reparse point')
    def test_linux_reparse_tag_is_rejected_even_if_not_a_python_symlink(self):
        import stat
        from types import SimpleNamespace
        from harness.workspace import ordinary
        alias = self.source / 'alias'
        alias.write_bytes(b'placeholder')
        original = Path.lstat
        def attributes(path, *args, **kwargs):
            if path == alias:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1,
                                       st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'lstat', autospec=True, side_effect=attributes):
            for operation in (lambda: FileTools(self.source).read('alias'),
                              lambda: ordinary(self.source, 'alias')):
                with self.assertRaisesRegex(FileError, 'workspace_link_rejected'):
                    operation()

    def test_static_policy_cannot_trust_workspace_executable_or_complex_syntax(self):
        (self.source / "ls").write_text("untrusted")
        for command in ("pwd", "ls -a -l .", "cat input.txt", "head -n 20 input.txt", "wc -c input.txt"):
            policy = classify(command, self.source)
            self.assertEqual(policy["decision"], "allow", command)
            self.assertTrue(policy["argv"][0].startswith("/usr/bin/"))
        for command in ("./ls", "ls; rm input.txt", "ls | cat", "ls > out", "ls $(pwd)", "ls *", "python -c 'print(1)'", "rm input.txt", "head -n 999 input.txt", "ls --recursive"):
            self.assertEqual(classify(command, self.source)["decision"], "require_approval", command)
        for command in ("cat ../secret", "cat /etc/passwd", "ls missing"):
            self.assertEqual(classify(command, self.source)["decision"], "deny", command)


class ShellPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "script.py").write_text("print(1)")
        self.sb = Sandbox(RunStore(self.root / "records"), self.root)
        self.sb.preflight = AsyncMock(return_value="sha256:test")
        self.sb.execute = AsyncMock(return_value={"exit_code": 0, "output": "ok", "timed_out": False, "truncated": False})
        self.approve = AsyncMock(return_value="approve")
        self.cancel = asyncio.Event()
        self.tools = ShellTools(self.root, Config(), self.approve, lambda *a, **k: None, self.cancel, sandbox=self.sb)

    async def execute(self, command):
        return await self.tools.execute(ToolCall("one", "run_command", json.dumps({"command": command, "timeout_seconds": 1})))

    async def test_allow_require_approval_deny(self):
        self.assertTrue((await self.execute("pwd")).ok)
        self.approve.assert_not_called()
        self.assertEqual(self.sb.execute.call_args.args[0]["argv"], ["/usr/bin/pwd"])
        self.assertTrue((await self.execute("python script.py")).ok)
        self.approve.assert_awaited_once()
        self.sb.execute.reset_mock()
        self.assertEqual((await self.execute("cat /etc/passwd")).error, "command_policy_denied")
        self.sb.execute.assert_not_called()

    async def test_reject_cancel_and_changed_script_never_create_container(self):
        self.approve.return_value = "reject"
        self.assertEqual((await self.execute("python script.py")).error, "approval_reject")
        self.approve.return_value = "approve"
        self.cancel.set()
        self.assertEqual((await self.execute("pwd")).error, "approval_cancelled")
        self.cancel.clear()
        async def change(spec):
            (self.root / "script.py").write_text("print(2)")
            return "approve"
        self.approve.side_effect = change
        self.assertEqual((await self.execute("python script.py; pwd")).error, "approval_script_changed")
        self.sb.execute.assert_not_called()

    async def test_missing_image_never_runs_host_command(self):
        self.sb.preflight.side_effect = SandboxError("sandbox_image_missing")
        self.assertEqual((await self.execute("pwd")).error, "sandbox_image_missing")
        self.sb.execute.assert_not_called()

    async def test_policy_error_denies_without_preflight_or_execution(self):
        with patch("harness.shell.classify", side_effect=RuntimeError("broken rule")):
            self.assertEqual((await self.execute("pwd")).error, "command_policy_denied")
        self.sb.preflight.assert_not_called()
        self.sb.execute.assert_not_called()

    async def test_complex_nested_shell_is_approved_as_one_call(self):
        command = "sh -c 'python script.py'"
        self.assertTrue((await self.execute(command)).ok)
        self.assertEqual(self.sb.execute.call_args.args[0]["argv"], ["/bin/sh", "-c", command])
        self.approve.assert_awaited_once()

    async def test_cleanup_uncertainty_propagates(self):
        self.sb.execute.side_effect = TerminationUnconfirmed()
        with self.assertRaises(TerminationUnconfirmed):
            await self.execute("pwd")

    async def test_post_creation_control_error_is_not_replayed(self):
        from harness.recovery import Recovery
        self.sb.execute.side_effect = SandboxError('container_inspect_failed')
        call = ToolCall('one', 'run_command', json.dumps({'command':'pwd', 'timeout_seconds':1}))
        result = await self.tools.execute(call)
        self.assertEqual(result.error, 'docker_execution_uncertain')
        recovery = Recovery(FileTools(self.root))
        recovery.observe(call, result)
        self.assertEqual(recovery.blocked(call).error, 'side_effect_uncertain_no_replay')


class ContainerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = RunStore(self.root / "records")
        self.sb = Sandbox(self.store, self.root)
        self.spec = {"call_id": "one", "image_id": "sha256:test", "argv": ["/usr/bin/pwd"], "timeout_seconds": 1}

    async def test_preflight_refuses_unavailable_engine_missing_or_untrusted_image(self):
        cases = [([{'exit_code':1,'output':''}], 'docker_linux_engine_unavailable'),
                 ([{'exit_code':0,'output':'linux'}, {'exit_code':1,'output':''}], 'sandbox_image_missing'),
                 ([{'exit_code':0,'output':'linux'}, {'exit_code':0,'output':json.dumps([{'Config':{'Labels':None}}])}], 'sandbox_image_untrusted')]
        for results, code in cases:
            with self.subTest(code=code):
                self.sb.call = AsyncMock(side_effect=results)
                with self.assertRaisesRegex(SandboxError, code):
                    await self.sb.preflight()
                self.assertFalse(any(c.args[0] == 'create' for c in self.sb.call.call_args_list))

    async def test_created_id_is_persisted_before_any_start_and_failed_restrictions_cleanup(self):
        self.sb.call = AsyncMock(return_value={"exit_code": 0, "output": "a" * 64})
        self.sb.lookup = AsyncMock(side_effect=SandboxError("inspection failed"))
        self.sb.cleanup = AsyncMock()
        with self.assertRaises(SandboxError):
            await self.sb.execute(self.spec, 100)
        saved = json.loads((self.store.directory / "sandbox.json").read_text())
        self.assertEqual(saved["containers"][0]["state"], "created")
        self.assertEqual(saved["containers"][0]["id"], "a" * 64)
        self.assertFalse(any(c.args[0] == "start" for c in self.sb.call.call_args_list))
        self.sb.cleanup.assert_awaited_once()

    async def test_creation_unknown_uses_registered_name_cleanup_even_without_id(self):
        self.sb.call = AsyncMock(side_effect=asyncio.CancelledError())
        self.sb.cleanup = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            await self.sb.execute(self.spec, 100)
        record = self.sb.records[0]
        self.assertIsNone(record["id"])
        self.sb.cleanup.assert_awaited_once_with(record)

    async def test_cleanup_failure_blocks_further_execution(self):
        record = {"name": "test", "labels": {}, "id": None}
        self.sb.records = [record]
        self.sb.lookup = AsyncMock(side_effect=SandboxError("offline"))
        with self.assertRaises(TerminationUnconfirmed):
            await self.sb.cleanup(record)
        self.assertTrue(self.sb.blocked)
        self.assertEqual(record["state"], "cleanup_failed")
        with self.assertRaises(TerminationUnconfirmed):
            await self.sb.execute(self.spec, 100)

    async def test_recovery_requires_all_labels_and_exact_recorded_name(self):
        self.store.write_json("sandbox.json", {"containers": [{"name": "harness-foreign", "state": "created",
                              "labels": {}, "spec": self.spec}]})
        self.store.emit("test")
        with self.assertRaises(TerminationUnconfirmed):
            await recover(self.root / "records")

    async def test_foreign_container_is_never_removed(self):
        record = {"name": "harness-test", "labels": {"org.harness.project": "agent-harness",
                  "org.harness.run": "ours", "org.harness.call": "one", "org.harness.owner": "ours"}, "id": None}
        self.sb.call = AsyncMock(side_effect=[{"exit_code": 0, "output": "a" * 64},
            {"exit_code": 0, "output": json.dumps([{"Id": "a" * 64, "Name": "/harness-test",
                "Config": {"Labels": {"org.harness.project": "agent-harness"}}}])}])
        self.sb.records = [record]
        with self.assertRaises(TerminationUnconfirmed):
            await self.sb.cleanup(record)
        self.assertFalse(any(c.args[0] == "rm" for c in self.sb.call.call_args_list))


class ArtifactTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_uses_manifest_and_rejects_changed_unlisted_or_linked_file(self):
        from harness.web import RunManager, APIError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = RunStore(root / "records")
            store.write_json("metadata.json", {"run_id": store.run_id})
            ws = Workspace(root, [], store)
            (ws.root / "out.txt").write_bytes(b"output")
            ws.collect()
            store.write_json("result.json", {"status": "unverified"})
            manager = RunManager(Config(model="test", base_url="https://example.invalid/v1", runs_dir=str(root / "records")))
            try:
                url = f"/api/runs/{store.run_id}/artifact?path=out.txt"
                response = await manager.dispatch("GET", url)
                self.assertEqual(response.body, b"output")
                (ws.root / "out.txt").write_bytes(b"changed")
                with self.assertRaises(APIError):
                    await manager.dispatch("GET", url)
                with self.assertRaises(APIError):
                    await manager.dispatch("GET", f"/api/runs/{store.run_id}/artifact?path=../secret")
                (ws.root / "out.txt").unlink()
                import os
                (root / "external").write_bytes(b"output")
                os.link(root / "external", ws.root / "out.txt")
                with self.assertRaises(APIError):
                    await manager.dispatch("GET", url)
            finally:
                await manager.shutdown()
