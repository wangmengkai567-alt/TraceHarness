"""收尾时核对最终文件、发布报告并同步会话终态。"""
from __future__ import annotations

import os

from .contracts import Halt, Status
from .memory import MemoryError
from .sessions import SessionError
from .store import utc_now


class RunReport:
    def __init__(self, calls, network, source_workspace, session_id, phase, elapsed):
        self.calls, self.network = calls, network
        self.source_workspace, self.session_id = source_workspace, session_id
        self.phase, self.elapsed = phase, elapsed
        self.sessions = None
        self.workspace = None
        self.context = None
        self.dispatcher = None
        self.memory_entries = []
        self.checks = []
        self.history = []

    def final_status(self, status, reason, manifest):
        if status not in {Status.COMPLETED, Status.UNVERIFIED}:
            return status, reason
        try:
            self.calls.check()
        except Halt as halt:
            return halt.status, halt.reason
        except MemoryError as error:
            return Status.FAILED, error.code
        if not manifest["complete"]:
            return Status.FAILED, "workspace_collection_incomplete"
        if status == Status.COMPLETED:
            for item in self.checks:
                if item["type"] == "shell":
                    continue
                final = self.workspace.final_files.get(os.path.normcase(item["path"]))
                if final != {"sha256": item["sha256"], "bytes": item["bytes"]}:
                    self.calls.store.emit("verified_file_changed", check_id=item["id"], path=item["path"])
                    return Status.FAILED, "verified_file_changed"
        return status, reason

    async def finish(self, status, reason, answer=None, *, stopped):
        store, sessions, session_id = self.calls.store, self.sessions, self.session_id
        context, dispatcher = self.context, self.dispatcher
        manifest = (self.workspace.collect(stopped) if self.workspace else
                    {"changes": [], "complete": False, "errors": ["workspace_not_prepared"]})
        status, reason = self.final_status(status, reason, manifest)
        operations = dispatcher.operations if dispatcher else []
        self.phase("finalizing")
        unverified_scope = "No verified completion; consult checks and unfinished work."
        unresolved = list(context.memory["unresolved"]) if context else []
        if dispatcher:
            unresolved.extend(dispatcher.recovery.unresolved.values())
        unresolved.extend({"call_id": op["call_id"], "tool": op["name"], "reason": op["error"]}
                          for op in operations if op["ok"] is None and op["name"] in {"write_file", "run_command"})
        result = store.redact({
            "schema_version": 1, "run_id": store.run_id, "status": status.value,
            "session_id": session_id,
            "reason": reason, "answer": answer, "verified": status == Status.COMPLETED,
            "turns": dispatcher.turn if dispatcher else 0, **self.calls.report(),
            "tool_calls": dispatcher.count if dispatcher else 0,
            "summary": context.summary if context else None,
            "long_term_memory": self.memory_entries,
            "elapsed_seconds": round(self.elapsed(), 3),
            "finished_at": utc_now(), "run_directory": str(store.directory),
            "state": context.snapshot() if context else None,
            "operations": operations, "artifacts": manifest["changes"], "workspace_manifest": manifest,
            "workspace": str(store.directory / "workspace"), "source_workspace": str(self.source_workspace),
            "checks": self.checks, "verification_attempts": len(self.history),
            "verification_history": self.history,
            "unresolved": unresolved,
            "unfinished_steps": [step for step in context.plan if step["status"] != "completed"] if context else [],
            "network": self.network.summary(), "citation_check": self.network.citation_check(answer),
            "completion_scope": "Only configured checks are verified." if status == Status.COMPLETED else
                                unverified_scope,
        })
        # 先完成序列化和磁盘同步。会话拒绝提交时，只发布失败报告。
        store.stage_json("result.json", result)
        session_error = None
        if sessions is not None:
            try:
                await sessions.update(session_id, store.run_id, status=status.value, state=result["state"])
            except SessionError as error:
                session_error = error.code
                result.update(status=Status.FAILED.value, reason=error.code, verified=False,
                              completion_scope=unverified_scope)
                store.stage_json("result.json", result)
        store.publish_json("result.json")
        if session_error:
            store.emit("session_error", session_id=session_id, code=session_error)
        elif sessions is not None:
            store.emit("session_run_finished", session_id=session_id, status=status.value)
        store.emit("run_finished", **result)
        return result
