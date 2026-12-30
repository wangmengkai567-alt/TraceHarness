"""任务执行主循环：请求模型 → 执行工具 → 回填结果 → 回答或独立验收。

Runner 统一控制总预算、取消、重试和恢复，具体操作委托给工具模块。
ModelCalls 负责每轮请求及重试，Runner 判断是否修正、派发工具或进入验收。
"""
from __future__ import annotations

import asyncio
import json
import time
import copy
import os
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Protocol, TypeVar

from .config import Config
from .contracts import Halt, ModelError, Status, ToolCall, ToolResult
from .models import Model
from .model_calls import ModelCalls
from .store import RunStore, utc_now
from .arithmetic import ArithmeticTools
from .tool_results import bound_result
from .files import FileError, FileTools
from .context import RunTools, TaskContext
from .processes import TerminationUnconfirmed
from .shell import ShellTools
from .recovery import Recovery, REPAIRABLE_MODEL_ERRORS
from .verification import brief_evidence, combine_checks, verify
from .search import NetworkTools, check_public_dns
from .workspace import Workspace
from .sandbox import Sandbox, recover
from .clarification import ClarificationTools
from .sessions import SessionError
from .compaction import parse_summary, summary_prompt, validate_summary
from .tokens import TokenCounter
from .memory import Memory, MemoryError, project_scope
from .ownership import RunRootError, RunRootLock, locked_run_root

T = TypeVar("T")


class Tools(Protocol):
    # 工具集接口：schemas 提供模型可见声明，execute 根据一次调用返回结构化结果。
    def schemas(self) -> list[dict]: ...
    async def execute(self, call: ToolCall) -> ToolResult: ...


class Runner:
    # 一个实例接收模型和能力依赖；每次 run 的计数、上下文及恢复状态在函数内创建。
    def __init__(self, config: Config, model: Model, *, tools: Tools | None = None,
                 secrets: tuple[str, ...] = (), approve=None, ask=None, phase=None,
                 network_transport=None, network_dns_check=check_public_dns):
        # Web 注入 approve/ask；未提供时不声明对应交互能力。phase 通知当前阶段。
        config.validate()
        self.config, self.model = config, model
        self.tools = tools if tools is not None else ArithmeticTools()
        self.secrets = secrets
        self.approve = approve
        self.ask = ask
        self.phase = phase if phase is not None else lambda value: None
        self.termination_unconfirmed = False
        self.network_transport, self.network_dns_check = network_transport, network_dns_check

    async def run(self, task: str, workspace: Path,
                  cancel: asyncio.Event | None = None, *, store: RunStore | None = None,
                  input_files: list[str] | None = None, sessions=None, session_id=None,
                  session_owner=None, request_id=None, request_signature=None,
                  root_lock: RunRootLock | None = None, task_checks: list[dict] | None = None) -> dict:
        # CLI/直接调用持锁到执行与清理结束；Web 借用服务生命周期内的同一把锁。
        with locked_run_root(Path(self.config.runs_dir), root_lock) as owner:
            if store is not None and store.directory.parent.resolve() != owner.root:
                raise RunRootError("run_root_lock_mismatch")
            return await self._run(task, workspace, cancel, store=store, input_files=input_files,
                sessions=sessions, session_id=session_id, session_owner=session_owner,
                request_id=request_id, request_signature=request_signature, root_lock=owner, task_checks=task_checks)

    async def _run(self, task: str, workspace: Path,
                   cancel: asyncio.Event | None = None, *, root_lock: RunRootLock,
                   store: RunStore | None = None, input_files: list[str] | None = None,
                   sessions=None, session_id=None, session_owner=None,
                   request_id=None, request_signature=None, task_checks: list[dict] | None = None) -> dict:
        # 先检查任务与目录，随后建立记录、能力包装和本次运行独立的预算/状态。
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task must not be empty")
        workspace = workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("workspace must be a directory")
        cancel = cancel if cancel is not None else asyncio.Event()
        extra = [] if task_checks is None else copy.deepcopy(task_checks)
        config = replace(self.config, checks=combine_checks(self.config, extra))
        network_key = os.environ.get("TAVILY_API_KEY", "")
        store = store if store is not None else RunStore(root_lock.root, self.secrets)
        if network_key and network_key not in store.secrets:
            store.secrets += (network_key,)
        network = NetworkTools(self.tools, config, store, network_key,
                               transport=self.network_transport, dns_check=self.network_dns_check)
        network.save()
        started = time.monotonic()
        # 使用单调时钟计算时限，避免系统时间调整影响总预算；日志时间另用 UTC。
        deadline = started + config.total_timeout_seconds
        turns = 0
        tool_calls = 0
        used_ids: set[str] = set()
        counter = None
        context = None
        run_tools = self.tools
        recovery = None
        operations = []
        copy_workspace = None
        source_workspace = workspace
        check_evidence = []
        verification_history = []
        model_repairs = 0
        concise_recovery = False
        session_history = None
        session_started = False
        session_failed = False
        group_seq = 0
        checks = config.checks
        memory = Memory(config, self.secrets)
        memory_entries, memory_refs = [], []
        project = project_scope(str(source_workspace))
        # 固定本次验收配置，避免外部修改列表影响正在运行的任务。
        store.write_json("metadata.json", {
            "schema_version": 1, "run_id": store.run_id, "started_at": utc_now(),
            "workspace": str(workspace), "task": task[:config.max_input_chars],
            "task_checks": extra,
            "task_truncated": len(task) > config.max_input_chars,
            "config": config.snapshot(), "mode": config.provider,
            "final_response_policy": "reserve_last_turn",
            "owner_pid": os.getpid(),
            "session_id": session_id,
        })
        store.emit("run_started", provider=config.provider)

        def check() -> None:
            # 在关键步骤前后共同检查取消和总时限，通过 Halt 跳到统一收尾路径。
            if cancel.is_set():
                raise Halt(Status.CANCELLED, "user_cancelled")
            if time.monotonic() >= deadline:
                raise Halt(Status.BUDGET_EXCEEDED, "total_timeout")
            if memory_refs and not memory.current(memory_refs, project):
                raise MemoryError("memory_changed_during_run")

        async def controlled(operation: Awaitable[T], timeout: float, code: str) -> T:
            # 同时等待操作完成和用户取消，并取“局部时限/剩余总时限”中较短的一个。
            remaining = deadline - time.monotonic()
            job = asyncio.ensure_future(operation)
            cancelled = asyncio.create_task(cancel.wait())
            try:
                check()
                done, _ = await asyncio.wait({job, cancelled}, timeout=min(timeout, remaining),
                                             return_when=asyncio.FIRST_COMPLETED)
                check()
                if cancelled in done:
                    raise Halt(Status.CANCELLED, "user_cancelled")
                if job not in done:
                    raise ModelError(code, retryable=code == "model_request_timeout")
                return job.result()
            finally:
                # 等待被取消的操作完成清理；若进程树无法确认退出，必须升级为运行失败。
                for pending in (job, cancelled):
                    if not pending.done():
                        pending.cancel()
                outcomes = await asyncio.gather(job, cancelled, return_exceptions=True)
                if any(isinstance(outcome, TerminationUnconfirmed) for outcome in outcomes):
                    self.termination_unconfirmed = True
                    raise Halt(Status.FAILED, "process_termination_unconfirmed")

        calls = ModelCalls(config, self.model, store, check, controlled)

        async def finish(status: Status, reason: str, answer: str | None = None) -> dict:
            # 所有终止路径共用：汇总回答、预算、证据、未决副作用和未完成计划并落盘。
            manifest = (copy_workspace.collect(not self.termination_unconfirmed)
                        if copy_workspace else {"changes": [], "complete": False, "errors": ["workspace_not_prepared"]})
            if status in {Status.COMPLETED, Status.UNVERIFIED}:
                try:
                    check()
                except Halt as halt:
                    status, reason = halt.status, halt.reason
                except MemoryError as error:
                    status, reason = Status.FAILED, error.code
                else:
                    if not manifest["complete"]:
                        status, reason = Status.FAILED, "workspace_collection_incomplete"
                    elif status == Status.COMPLETED:
                        for item in check_evidence:
                            if item["type"] == "shell":
                                continue
                            final = copy_workspace.final_files.get(os.path.normcase(item["path"]))
                            if final != {"sha256": item["sha256"], "bytes": item["bytes"]}:
                                status, reason = Status.FAILED, "verified_file_changed"
                                store.emit("verified_file_changed", check_id=item["id"], path=item["path"])
            self.phase("finalizing")
            unverified_scope = "No verified completion; consult checks and unfinished work."
            unresolved = list(context.memory["unresolved"]) if context else []
            if recovery:
                unresolved.extend(recovery.unresolved.values())
            unresolved.extend({"call_id": op["call_id"], "tool": op["name"], "reason": op["error"]}
                              for op in operations if op["ok"] is None and op["name"] in {"write_file", "run_command"})
            result = store.redact({
                "schema_version": 1, "run_id": store.run_id, "status": status.value,
                "session_id": session_id,
                "reason": reason, "answer": answer, "verified": status == Status.COMPLETED,
                "turns": turns, **calls.report(), "tool_calls": tool_calls,
                "summary": context.summary if context else None,
                "long_term_memory": memory_entries,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "finished_at": utc_now(), "run_directory": str(store.directory),
                "state": context.snapshot() if context else None,
                "operations": operations, "artifacts": manifest["changes"], "workspace_manifest": manifest,
                "workspace": str(store.directory / "workspace"), "source_workspace": str(source_workspace),
                "checks": check_evidence, "verification_attempts": len(verification_history),
                "verification_history": verification_history,
                "unresolved": unresolved,
                "unfinished_steps": [step for step in context.plan if step["status"] != "completed"] if context else [],
                "network": network.summary(), "citation_check": network.citation_check(answer),
                "completion_scope": "Only configured checks are verified." if status == Status.COMPLETED else
                                    unverified_scope,
            })
            # 先完成序列化和磁盘同步。会话拒绝提交时，只发布失败报告。
            store.stage_json("result.json", result)
            session_error = None
            if session_started and not session_failed:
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
            elif session_started and not session_failed:
                store.emit("session_run_finished", session_id=session_id, status=status.value)
            store.emit("run_finished", **result)
            return result

        async def save_group(group):
            nonlocal group_seq
            if sessions:
                _, duplicate = await controlled(sessions.update(session_id, store.run_id,
                    messages=store.redact(group), group_seq=group_seq + 1,
                    state=store.redact(context.snapshot())), 3, "session_timeout")
                group_seq += 1
                store.emit("session_group_saved", session_id=session_id, group_seq=group_seq,
                           call_ids=[message["tool_call_id"] for message in group[1:]], duplicate=duplicate)
            context.record_group(group)

        def request_chars(messages, schemas):
            return len(json.dumps({"messages": messages, "tools": schemas}, ensure_ascii=False))

        async def compact_context(messages, schemas, compose):
            groups = context.compressible_groups(config.recent_history_turns)
            if not groups:
                return
            previous = copy.deepcopy(context.summary)
            summary_messages = summary_prompt(previous, groups, config.max_summary_chars)
            summary_input_chars = request_chars(summary_messages, [])
            before = request_chars(messages, schemas)
            details = {"session_id": session_id, "version": previous["version"] + 1,
                       "from_group_seq": previous["covered_group_seq"] + 1,
                       "covered_group_seq": groups[-1]["group_seq"],
                       "input_chars_before": before, "summary_input_chars": summary_input_chars,
                       "input_tokens_before_estimate": counter.count(messages, schemas),
                       "summary_input_tokens_estimate": counter.count(summary_messages, []),
                       "threshold_tokens": config.compaction_threshold(),
                       "tokenizer_encoding": config.tokenizer_encoding}
            began = time.monotonic()
            try:
                if summary_input_chars > config.max_input_chars:
                    raise Halt(Status.BUDGET_EXCEEDED, "summary_input_char_limit")
                if details["summary_input_tokens_estimate"] + config.max_completion_tokens > config.model_context_window * 95 // 100:
                    raise Halt(Status.BUDGET_EXCEEDED, "summary_input_token_limit")
                try:
                    response = await calls.request(summary_messages, [], turn=turns, summary=details, groups=groups,
                                                   input_tokens=details["summary_input_tokens_estimate"])
                except ModelError as error:
                    if error.code == "model_completion_token_limit":
                        raise Halt(Status.BUDGET_EXCEEDED, "summary_completion_token_limit") from None
                    code = error.code if error.code.startswith("summary_") else "summary_" + error.code
                    raise ModelError(code) from None
                candidate = store.redact(parse_summary(response, previous, groups[-1]["group_seq"],
                                                      config.max_summary_chars))
                validate_summary(candidate, len(context.groups), config.max_summary_chars)
                after = request_chars(compose(candidate), schemas)
                after_tokens = counter.count(compose(candidate), schemas)
                if after > config.max_input_chars:
                    raise Halt(Status.BUDGET_EXCEEDED, "summary_input_still_exceeded")
                if after_tokens + config.max_completion_tokens > config.model_context_window * 95 // 100:
                    raise Halt(Status.BUDGET_EXCEEDED, "summary_input_token_limit")
                if after >= before or after_tokens >= details["input_tokens_before_estimate"]:
                    raise ModelError("summary_not_reduced")
                if sessions:
                    await controlled(sessions.save_summary(session_id, store.run_id, previous,
                        candidate, group_seq), 3, "summary_storage_timeout")
                # Only a confirmed Redis commit advances the model-visible coverage.
                context.summary = candidate
                store.write_json("summary.json", candidate)
                store.emit("summary_updated", **details, input_chars_after=after,
                           input_tokens_after_estimate=after_tokens,
                           summary_chars=len(candidate["text"]), usage=response.usage or None,
                           elapsed_seconds=round(time.monotonic() - began, 3), summary=candidate)
                return
            except (Halt, ModelError, SessionError, asyncio.CancelledError) as error:
                reason = (error.reason if isinstance(error, Halt) else
                          error.code if isinstance(error, (ModelError, SessionError)) else "task_cancelled")
                store.emit("summary_failed", **details, code=reason,
                           elapsed_seconds=round(time.monotonic() - began, 3))
                raise

        def require_tool_budget(count, purpose):
            remaining = config.max_tool_calls - tool_calls
            if count > remaining:
                store.emit("tool_dispatch_blocked", reason="tool_call_limit", purpose=purpose,
                           requested=count, remaining=remaining)
                raise Halt(Status.BUDGET_EXCEEDED, "tool_call_limit")

        async def dispatch(call: ToolCall, purpose="task") -> ToolResult:
            # 工具和验收共用的执行入口：计数 → 记录 → 恢复检查 → 执行 → 保存反馈。
            nonlocal tool_calls
            check()
            tool_calls += 1
            if sessions and purpose == "verification":
                await controlled(sessions.update(session_id, store.run_id,
                    pending=[{"call_id": call.id, "name": call.name, "outcome": "unknown"}]), 3, "session_timeout")
            store.emit("tool_requested", call_id=call.id, name=call.name, arguments=call.arguments, purpose=purpose)
            tool_started = time.monotonic()
            record = {"turn": turns, "call_id": call.id, "name": call.name, "purpose": purpose,
                      "ok": None, "error": "operation_interrupted_or_outcome_unknown"}
            operations.append(record)
            # 先登记“结果未知”，即使执行中断，报告仍能反映这次操作曾被请求。
            result = recovery.blocked(call, purpose=purpose)
            if result is None:
                try:
                    # Shell 外层时限要容纳审批等待与命令执行；各阶段仍受总时限约束。
                    timeout = (config.user_wait_timeout_seconds if call.name == "ask_user" and self.ask else
                               config.approval_timeout_seconds + config.shell_timeout_seconds + 1
                               if call.name == "run_command" and self.approve else
                               config.search_timeout_seconds if call.name == "web_search" else
                               config.extract_timeout_seconds if call.name == "read_webpage" else config.tool_timeout_seconds)
                    result = await controlled(run_tools.execute(call), timeout,
                                              "user_wait_timeout" if call.name == "ask_user" and self.ask else
                                              "network_timeout" if call.name in {"web_search", "read_webpage"} else "tool_timeout")
                except TerminationUnconfirmed:
                    self.termination_unconfirmed = True
                    raise Halt(Status.FAILED, "process_termination_unconfirmed") from None
                except Halt:
                    raise
                except ModelError as error:
                    if error.code == "user_wait_timeout":
                        raise Halt(Status.BUDGET_EXCEEDED, error.code) from None
                    result = ToolResult(False, error=error.code)
                except Exception:
                    result = ToolResult(False, error="tool_execution_error")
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
                await controlled(sessions.update(session_id, store.run_id, pending=[]), 3, "session_timeout")
            check()
            if recovery.repeats >= config.max_consecutive_failures:
                raise Halt(Status.FAILED, "repeated_tool_failure")
            return result

        try:
            # 第一阶段：加载规范快照、初始化计划记忆，并组合本次可用的工具。
            check()
            memory_entries = memory.retrieve(project, task)
            memory_refs = [{key: entry[key] for key in ("id", "version", "scope")} for entry in memory_entries]
            if sessions:
                doc, session_history = await controlled(sessions.begin(session_id, os.path.normcase(str(workspace)),
                    store.run_id, store.redact(task), session_owner, request_id,
                    previous_run_finished=True, request_signature=request_signature,
                    memory=memory, memory_refs=memory_refs), 3, "session_timeout")
                group_seq = len(doc["groups"])
                session_started = True
                store.emit("session_loaded", session_id=session_id, group_count=group_seq,
                           recent_groups=config.recent_history_turns)
                # This is an evidence snapshot only; subsequent loads always use Redis.
                store.write_json("session.json", sessions.public(doc))
                memory_refs = doc["memory_dependencies"][store.run_id]
                invalidated_runs = sorted(set(doc["memory_invalidated_runs"]) - set(session_history["memory_invalidated_runs"]))
                if invalidated_runs:
                    store.emit("long_term_memory_invalidated", run_ids=invalidated_runs,
                               note="Derived history and summary withheld; raw audit history retained.")
            store.write_json("long_term_memory.json", {"entries": memory_entries, "references": memory_refs})
            store.emit("long_term_memory_selected", references=memory_refs,
                       sources=[entry["source"] for entry in memory_entries])
            await controlled(recover(root_lock.root, root_lock=root_lock), 60, "sandbox_recovery_timeout")
            for name in input_files or []:
                candidate = (source_workspace / name).resolve()
                if candidate.parent == memory.path.parent and candidate.name in {
                        memory.path.name, memory.path.name + "-journal", memory.path.name + "-wal", memory.path.name + "-shm"}:
                    raise MemoryError("memory_database_not_an_input")
            copy_workspace = Workspace(workspace, [] if input_files is None else input_files, store)
            workspace = copy_workspace.root
            metadata = json.loads((store.directory / "metadata.json").read_text(encoding="utf-8"))
            metadata.update(input_files=list(copy_workspace.baseline), execution_workspace=str(workspace),
                            history_groups=group_seq)
            store.write_json("metadata.json", metadata)
            sandbox = Sandbox(store, workspace, copy_workspace.rules)
            store.emit("workspace_selected", source_workspace=str(source_workspace), workspace=str(workspace))
            files = FileTools(workspace, config.max_file_bytes, config.max_directory_entries)
            try:
                rules = files.rules(config.max_rules_bytes)
            except FileError as error:
                raise Halt(Status.FAILED, "rules_" + str(error)) from None
            except (OSError, ValueError, RuntimeError):
                raise Halt(Status.FAILED, "rules_access_error") from None
            store.write_json("rules.json", rules)
            store.emit("rules_loaded", **rules)
            context = TaskContext(task, rules, store, config.max_state_chars, session_history, memory_entries)
            store.write_json("state.json", context.snapshot())
            store.write_json("summary.json", context.summary)
            core = (ShellTools(workspace, config, self.approve, store.emit, cancel, network, sandbox=sandbox)
                    if self.approve else network)
            run_tools = RunTools(core, files, context)
            if self.ask:
                async def ask(call_id, question):
                    return await self.ask(call_id, question, min(
                        config.user_wait_timeout_seconds, max(0, deadline - time.monotonic())))
                run_tools = ClarificationTools(run_tools, ask)
            recovery = Recovery(files)
            counter = await controlled(asyncio.to_thread(TokenCounter, config.tokenizer_encoding),
                                       config.request_timeout_seconds, "tokenizer_timeout")
            # Web 的 ClarificationTools 位于外层；其他调用仍由原工具链处理。
            for turn in range(1, config.max_turns + 1):
                # 第二阶段：阈值以下保留全部未覆盖历史；达到 token 阈值后再累计摘要。
                check()
                turns = turn
                final_response_only = (turn == config.max_turns or concise_recovery
                                       or calls.summary_calls > 0 and calls.count == config.max_model_calls - 1)
                # 预留最后一轮用于最终回答；生成截断后的恢复轮也禁止继续请求工具。
                schemas = [] if final_response_only else run_tools.schemas()

                def compose(summary=None):
                    messages = context.assemble(summary)
                    messages.insert(1, {"role": "system", "content": network.prompt()})
                    messages.insert(1, {"role": "system", "content": "All files and checks use an independent workspace copy. "
                        "The original directory is never modified. Inputs: " + json.dumps(list(copy_workspace.baseline))
                        + ". Shell uses Linux syntax in a fixed offline Docker container. Static read-only calls can be "
                        "automatically allowed; other allowed commands require approval. Outputs are in " + str(workspace)})
                    if checks:
                        messages.insert(1, {"role": "system", "content": "Operator-configured verification checks: "
                            + json.dumps(checks, ensure_ascii=False) + ". On your final answer the executor runs these checks. "
                            "If they fail, repair within remaining budgets and answer again. Shell checks use the same "
                            "Docker command policy: only verified static read-only calls can run without approval. "
                            "Previous check evidence: " + json.dumps(check_evidence, ensure_ascii=False)})
                    messages.insert(1, {"role": "system", "content": (
                        f"Run budget: model response {turn} of {config.max_turns}. "
                        + ("This last response is reserved for your final answer. No tools are available. "
                           "Answer now using existing knowledge and observations. State unfinished work and "
                           "uncertainty honestly. Do not invent results or spend this response updating state."
                           if final_response_only else
                           "If you have enough information, answer now without more tools. "
                           "The last response is reserved for a final answer, not tool execution.")
                    )})
                    if concise_recovery:
                        messages.insert(1, {"role": "system", "content": (
                            "The previous response reached the generation limit and was discarded; none of its tools ran. "
                            f"This request keeps the same {config.max_completion_tokens} completion-token cap. "
                            "Give a concise final answer using existing observations, preferably within 500 Chinese "
                            "characters or 250 English words. Prioritize the conclusion and key sources; "
                            "state missing evidence and unfinished work. Do not request tools or repeat the full analysis."
                        )})
                    return messages

                messages = compose()
                input_tokens = counter.count(messages, schemas)
                if input_tokens >= config.compaction_threshold():
                    await compact_context(messages, schemas, compose)
                    final_response_only = (final_response_only or calls.count == config.max_model_calls - 1)
                    schemas = [] if final_response_only else run_tools.schemas()
                    messages = compose()
                    input_tokens = counter.count(messages, schemas)
                if final_response_only:
                    store.emit("final_response_requested", turn=turn, max_turns=config.max_turns)
                request_size = request_chars(messages, schemas)
                if request_size > config.max_input_chars:
                    raise Halt(Status.BUDGET_EXCEEDED, "input_char_limit")
                if input_tokens + config.max_completion_tokens > config.model_context_window * 95 // 100:
                    raise Halt(Status.BUDGET_EXCEEDED, "input_token_limit")
                measurement = {"input_chars": request_size, "input_tokens_estimate": input_tokens,
                    "tokenizer_encoding": config.tokenizer_encoding, "model_context_window": config.model_context_window,
                    "threshold_tokens": config.compaction_threshold(), "summary_version": context.summary["version"],
                    "covered_group_seq": context.summary["covered_group_seq"],
                    "retained_groups": len(context.groups) - context.summary["covered_group_seq"]}
                store.emit("context_measured", **measurement)
                store.write_json("context.json", measurement)
                try:
                    reply = await calls.request(messages, schemas, turn=turn, input_tokens=input_tokens,
                                                final=final_response_only)
                except ModelError as error:
                    # 格式修复进入新一轮；暂时性网络错误已在本轮退避重试。
                    if error.code == "model_completion_token_limit":
                        # 截断回复中的工具一律不执行；若已在最终回答轮，则以预算耗尽结束。
                        if final_response_only:
                            raise Halt(Status.BUDGET_EXCEEDED, "completion_token_limit") from None
                        concise_recovery = True
                        store.emit("model_concise_answer_requested", turn=turn,
                                   max_completion_tokens=config.max_completion_tokens)
                        continue
                    if error.code in REPAIRABLE_MODEL_ERRORS and model_repairs < config.max_model_repairs and not final_response_only:
                        model_repairs += 1
                        store.emit("model_repair_requested", code=error.code, repair=model_repairs)
                        context.notices.append({"role": "user", "content": "Executor rejected the model response: "
                                        + error.code + ". No tools from that response ran. Return a valid response."})
                        continue
                    raise
                check()
                message = reply.message()
                ids = [call.id for call in reply.tool_calls]
                if len(set(ids)) != len(ids) or used_ids.intersection(ids):
                    # 工具 ID 在整个运行内必须唯一，否则反馈可能绑定到错误的调用。
                    if model_repairs >= config.max_model_repairs or final_response_only:
                        raise ModelError("duplicate_tool_call_id")
                    model_repairs += 1
                    store.emit("model_repair_requested", code="duplicate_tool_call_id", repair=model_repairs)
                    context.notices.append({"role": "user", "content": "Duplicate tool call ID rejected; none of this response's tools ran. Use new IDs."})
                    continue
                used_ids.update(ids)
                if final_response_only and reply.tool_calls:
                    # 即使适配器无视空工具列表仍返回调用，执行器也会拒绝，保住最终回答轮。
                    store.emit("tool_dispatch_blocked", reason="final_response_only")
                    raise Halt(Status.BUDGET_EXCEEDED, "turn_limit")
                require_tool_budget(len(reply.tool_calls), "task")
                group = [message]
                if len(reply.tool_calls) > 1 and any(call.name == "ask_user" for call in reply.tool_calls):
                    # Validate the whole batch before dispatching even its first operation.
                    tool_calls += len(reply.tool_calls)
                    store.emit("tool_batch_rejected", reason="ask_user_must_be_only_tool",
                               call_ids=ids)
                    for call in reply.tool_calls:
                        group.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(
                            ToolResult(False, error="ask_user_must_be_only_tool").wire())})
                    await save_group(group)
                    continue
                if not reply.tool_calls:
                    # 第三阶段：无工具调用代表模型提交最终回答；是否验证成功由检查决定。
                    if not reply.content or not reply.content.strip():
                        raise ModelError("model_empty_response")
                    await save_group(group)
                    if not checks:
                        # 没有配置检查时只能标记为未验证，不能凭模型回答标记 completed。
                        outcome = (Status.UNVERIFIED, "model_finished_without_verifier", reply.content)
                        break
                    require_tool_budget(sum(spec["type"] == "shell" for spec in checks), "verification")
                    attempt = len(verification_history) + 1
                    self.phase("verifying")
                    store.emit("verification_started", attempt=attempt, turn=turn)
                    check_evidence = []
                    batch = {"attempt": attempt, "turn": turn, "passed": None}
                    verification_history.append(batch)
                    began = time.monotonic()
                    try:
                        await verify(checks, files, dispatch, check, store, check_evidence)
                    finally:
                        batch.update(elapsed_ms=round((time.monotonic() - began) * 1000),
                                     checks=brief_evidence(check_evidence))
                    passed = all(item["passed"] for item in check_evidence)
                    batch["passed"] = passed
                    store.emit("verification_finished", attempt=attempt, passed=passed, checks=check_evidence)
                    self.phase("running")
                    if passed:
                        outcome = (Status.COMPLETED, "configured_checks_passed", reply.content)
                        break
                    if (final_response_only or attempt >= config.max_verification_attempts
                            or not recovery.can_retry_checks(checks)):
                        outcome = (Status.VERIFICATION_FAILED, "configured_checks_failed", reply.content)
                        break
                    context.notices.append({"role": "user", "content": "Executor verification failed. Correct the work and plan if possible, "
                                    "then give a new final answer; shell checks use the same Docker policy and one-use approval. Evidence: "
                                    + json.dumps(check_evidence, ensure_ascii=False)})
                    continue
                if sessions:
                    if group_seq >= config.max_session_groups:
                        raise SessionError("session_group_limit")
                    await controlled(sessions.update(session_id, store.run_id,
                        pending=[{"call_id": call.id, "name": call.name, "outcome": "unknown"} for call in reply.tool_calls]),
                        3, "session_timeout")
                for call in reply.tool_calls:
                    # 顺序执行本轮工具，再将对应 tool_call_id 的反馈作为同组历史交回模型。
                    result = await dispatch(call)
                    group.append({"role": "tool", "tool_call_id": call.id,
                                     "content": json.dumps(result.wire(), ensure_ascii=False)})
                await save_group(group)
            else:
                raise Halt(Status.BUDGET_EXCEEDED, "turn_limit")
        except Halt as halt:
            return await finish(halt.status, halt.reason)
        except SessionError as error:
            session_failed = True
            store.emit("session_error", session_id=session_id, code=error.code)
            return await finish(Status.FAILED, error.code)
        except MemoryError as error:
            store.emit("long_term_memory_error", code=error.code)
            return await finish(Status.FAILED, error.code)
        except ModelError as error:
            return await finish(Status.FAILED, error.code)
        except FileError as error:
            return await finish(Status.FAILED, "workspace_" + str(error))
        except asyncio.CancelledError:
            # 宿主直接取消协程时也保存终态，然后继续向上传播取消信号。
            await finish(Status.CANCELLED, "task_cancelled")
            raise
        except Exception:
            # 未知异常只记录固定错误码，避免原始异常中的传输凭据进入运行记录。
            return await finish(Status.FAILED, "internal_error")
        else:
            # 收尾只执行一次，存储故障不能重新进入运行异常处理并改写终态。
            return await finish(*outcome)
