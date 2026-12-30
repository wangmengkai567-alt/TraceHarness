"""工具派发与预算。模型请求和执行器检查共享计数与副作用保护。"""
from __future__ import annotations

import time

from .contracts import Halt, ModelError, Status, ToolCall, ToolResult
from .processes import TerminationUnconfirmed
from .recovery import Recovery
from .tool_results import bound_result


class ToolDispatcher:
    def __init__(self, calls, tools, files, *, shell, can_ask, sessions, session_id):
        self.calls, self.tools = calls, tools
        self.shell, self.can_ask = shell, can_ask
        self.sessions, self.session_id = sessions, session_id
        self.recovery = Recovery(files)
        self.operations = []
        self.count = 0
        self.turn = 0

    def require_budget(self, count, purpose):
        remaining = self.calls.config.max_tool_calls - self.count
        if count > remaining:
            self.calls.store.emit("tool_dispatch_blocked", reason="tool_call_limit", purpose=purpose,
                                  requested=count, remaining=remaining)
            raise Halt(Status.BUDGET_EXCEEDED, "tool_call_limit")

    def timeout(self, name):
        config = self.calls.config
        if name == "ask_user" and self.can_ask:
            return config.user_wait_timeout_seconds, "user_wait_timeout"
        if name == "run_command" and self.shell:
            # Shell 外层时限容纳审批等待与命令执行，各阶段仍受总时限约束。
            return config.approval_timeout_seconds + config.shell_timeout_seconds + 1, "tool_timeout"
        if name == "web_search":
            return config.search_timeout_seconds, "network_timeout"
        if name == "read_webpage":
            return config.extract_timeout_seconds, "network_timeout"
        return config.tool_timeout_seconds, "tool_timeout"

    async def execute(self, call, purpose):
        timeout, code = self.timeout(call.name)
        try:
            if purpose == "verification":
                if not self.shell:
                    return ToolResult(False, error="unknown_tool")
                operation = self.shell.execute(call, verification=True)
            else:
                operation = self.tools.execute(call)
            return await self.calls.controlled(operation, timeout, code)
        except (Halt, TerminationUnconfirmed):
            raise
        except ModelError as error:
            if error.code == "user_wait_timeout":
                raise Halt(Status.BUDGET_EXCEEDED, error.code) from None
            return ToolResult(False, error=error.code)
        except Exception:
            return ToolResult(False, error="tool_execution_error")

    async def dispatch(self, call: ToolCall, purpose="task") -> ToolResult:
        calls, recovery = self.calls, self.recovery
        config, store = calls.config, calls.store
        sessions, session_id = self.sessions, self.session_id
        calls.check()
        self.count += 1
        if sessions and purpose == "verification":
            await calls.controlled(sessions.update(session_id, store.run_id,
                pending=[{"call_id": call.id, "name": call.name, "outcome": "unknown"}]), 3, "session_timeout")
        store.emit("tool_requested", call_id=call.id, name=call.name, arguments=call.arguments, purpose=purpose)
        tool_started = time.monotonic()
        record = {"turn": self.turn, "call_id": call.id, "name": call.name, "purpose": purpose,
                  "ok": None, "error": "operation_interrupted_or_outcome_unknown"}
        self.operations.append(record)
        # 先登记“结果未知”，即使执行中断，报告仍能反映这次操作曾被请求。
        result = recovery.blocked(call, purpose=purpose)
        if result is None:
            result = await self.execute(call, purpose)
        delivered = bound_result(result, config.max_output_chars)
        recovery.observe(call, delivered if call.name == "read_file" else result, purpose=purpose)
        # 操作证据由真实返回值提取；模型声称“已创建”的文件不直接列为产物。
        record.update(ok=result.ok, error=result.error, elapsed_ms=round((time.monotonic() - tool_started) * 1000))
        if isinstance(result.data, dict):
            record["evidence"] = {key: value for key, value in result.data.items()
                                  if key in {"path", "sha256", "bytes", "exit_code", "timed_out"}}
        result = delivered
        if call.name == "ask_user" and result.ok:
            calls.answers[call.id] = result.data["question_id"]
        store.emit("tool_responded", call_id=call.id, name=call.name, result=result.wire(), purpose=purpose)
        if sessions and purpose == "verification":
            await calls.controlled(sessions.update(session_id, store.run_id, pending=[]), 3, "session_timeout")
        calls.check()
        if recovery.repeats >= config.max_consecutive_failures:
            raise Halt(Status.FAILED, "repeated_tool_failure")
        return result
