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
from .diffs import line_diff
from .store import RunStore, utc_now
from .arithmetic import ArithmeticTools
from .dispatch import ToolDispatcher
from .finalization import RunReport
from .files import FileError, FileTools
from .context import RunTools, TaskContext
from .processes import TerminationUnconfirmed
from .shell import ShellTools
from .recovery import REPAIRABLE_MODEL_ERRORS
from .verification import brief_evidence, combine_checks, repair_notice, verification_scripts, verify
from .search import NetworkTools, check_public_dns
from .workspace import Workspace
from .sandbox import Sandbox, recover
from .clarification import ClarificationTools
from .sessions import SessionError
from .model_input import ModelInput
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
                 secrets: tuple[str, ...] = (), approve=None, ask=None, phase=None, on_text=None,
                 network_transport=None, network_dns_check=check_public_dns):
        # Web 注入 approve/ask；未提供时不声明对应交互能力。phase 通知当前阶段。
        config.validate()
        self.config, self.model = config, model
        self.tools = tools if tools is not None else ArithmeticTools()
        self.secrets = secrets
        self.approve = approve
        self.ask = ask
        self.on_text = on_text
        self.phase = phase if phase is not None else lambda value: None
        self.termination_unconfirmed = False
        self.network_transport, self.network_dns_check = network_transport, network_dns_check

    async def run(self, task: str, workspace: Path,
                  cancel: asyncio.Event | None = None, *, store: RunStore | None = None,
                  input_files: list[str] | None = None, uploads: dict[str, bytes] | None = None,
                  sessions=None, session_id=None,
                  session_owner=None, request_id=None, request_signature=None,
                  root_lock: RunRootLock | None = None, task_checks: list[dict] | None = None) -> dict:
        # workspace 是输入来源，准备完成后工具只使用本次运行的工作副本。
        # CLI 和直接调用持锁到清理结束。Web 运行借用服务已持有的记录目录锁。
        with locked_run_root(Path(self.config.runs_dir), root_lock) as owner:
            if store is not None and store.directory.parent.resolve() != owner.root:
                raise RunRootError("run_root_lock_mismatch")
            return await self._run(task, workspace, cancel, store=store, input_files=input_files, uploads=uploads,
                sessions=sessions, session_id=session_id, session_owner=session_owner,
                request_id=request_id, request_signature=request_signature, root_lock=owner, task_checks=task_checks)

    async def _run(self, task: str, workspace: Path,
                   cancel: asyncio.Event | None = None, *, root_lock: RunRootLock,
                   store: RunStore | None = None, input_files: list[str] | None = None,
                   uploads: dict[str, bytes] | None = None,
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
        used_ids = set()
        model_repairs = 0
        concise_recovery = False
        session_history = None
        group_seq = 0
        checks = config.checks
        memory = Memory(config, self.secrets)
        memory_refs = []
        project = project_scope(str(workspace))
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
            # 先检查取消和总时限，只有局部超时才使用传入的错误码。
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

        calls = ModelCalls(config, self.model, store, check, controlled, self.on_text)
        report = RunReport(calls, network, workspace, session_id, self.phase, lambda: time.monotonic() - started)

        async def finish(status: Status, reason: str, answer: str | None = None) -> dict:
            return await report.finish(status, reason, answer, stopped=not self.termination_unconfirmed)

        async def save_group(group):
            # 先确认整组会话写入，再推进本地组号，避免后续请求引用未提交的交互。
            nonlocal group_seq
            if sessions:
                _, duplicate = await controlled(sessions.update(session_id, store.run_id,
                    messages=store.redact(group), group_seq=group_seq + 1,
                    state=store.redact(context.snapshot())), 3, "session_timeout")
                group_seq += 1
                store.emit("session_group_saved", session_id=session_id, group_seq=group_seq,
                           call_ids=[message["tool_call_id"] for message in group[1:]], duplicate=duplicate)
            context.record_group(group)

        try:
            # 第一阶段：加载规范快照、初始化计划记忆，并组合本次可用的工具。
            check()
            report.memory_entries = memory.retrieve(project, task)
            # 这里先记录直接命中的条目。会话开始时还会合并从历史继承的版本依赖。
            memory_refs = [{key: entry[key] for key in ("id", "version", "scope")} for entry in report.memory_entries]
            if sessions:
                doc, session_history = await controlled(sessions.begin(session_id, os.path.normcase(str(workspace)),
                    store.run_id, store.redact(task), session_owner, request_id,
                    previous_run_finished=True, request_signature=request_signature,
                    memory=memory, memory_refs=memory_refs), 3, "session_timeout")
                group_seq = len(doc["groups"])
                report.sessions = sessions
                store.emit("session_loaded", session_id=session_id, group_count=group_seq,
                           recent_groups=config.recent_history_turns)
                # session.json 供运行复盘使用，续聊所需的上下文从 Redis 读取。
                store.write_json("session.json", sessions.public(doc))
                memory_refs = doc["memory_dependencies"][store.run_id]
                invalidated_runs = sorted(set(doc["memory_invalidated_runs"]) - set(session_history["memory_invalidated_runs"]))
                if invalidated_runs:
                    store.emit("long_term_memory_invalidated", run_ids=invalidated_runs,
                               note="Derived history and summary withheld; raw audit history retained.")
            store.write_json("long_term_memory.json", {"entries": report.memory_entries, "references": memory_refs})
            store.emit("long_term_memory_selected", references=memory_refs,
                       sources=[entry["source"] for entry in report.memory_entries])
            await controlled(recover(root_lock.root, root_lock=root_lock), 60, "sandbox_recovery_timeout")
            for name in input_files or []:
                candidate = (report.source_workspace / name).resolve()
                if candidate.parent == memory.path.parent and candidate.name in {
                        memory.path.name, memory.path.name + "-journal", memory.path.name + "-wal", memory.path.name + "-shm"}:
                    raise MemoryError("memory_database_not_an_input")
            report.workspace = Workspace(workspace, [] if input_files is None else input_files, store,
                                         verification_scripts=verification_scripts(checks), uploads=uploads)
            workspace = report.workspace.root
            metadata = json.loads((store.directory / "metadata.json").read_text(encoding="utf-8"))
            if uploads:
                metadata["uploaded_files"] = list(uploads)
                uploads.clear()
            metadata.update(input_files=list(report.workspace.manifest["inputs"]), execution_workspace=str(workspace),
                            history_groups=group_seq)
            store.write_json("metadata.json", metadata)
            sandbox = Sandbox(store, workspace, report.workspace.rules, verifiers=report.workspace.verifiers)
            store.emit("workspace_selected", source_workspace=str(report.source_workspace), workspace=str(workspace))
            files = FileTools(workspace, config.max_file_bytes, config.max_directory_entries,
                              reserved_paths=report.workspace.verifiers,
                              on_edit=lambda call_id, path, before, after: store.emit(
                                  "file_edited", call_id=call_id, path=path, **line_diff(before, after)))
            try:
                rules = files.rules(config.max_rules_bytes)
            except FileError as error:
                raise Halt(Status.FAILED, "rules_" + str(error)) from None
            except (OSError, ValueError, RuntimeError):
                raise Halt(Status.FAILED, "rules_access_error") from None
            store.write_json("rules.json", rules)
            store.emit("rules_loaded", **rules)
            context = TaskContext(task, rules, store, config.max_state_chars, session_history, report.memory_entries)
            report.context = context
            store.write_json("state.json", context.snapshot())
            store.write_json("summary.json", context.summary)
            shell = (ShellTools(workspace, config, self.approve, store.emit, cancel, network, sandbox=sandbox)
                     if self.approve else None)
            run_tools = RunTools(shell if shell else network, files, context)
            if self.ask:
                async def ask(call_id, question):
                    return await self.ask(call_id, question, min(
                        config.user_wait_timeout_seconds, max(0, deadline - time.monotonic())))
                run_tools = ClarificationTools(run_tools, ask)
            dispatcher = ToolDispatcher(calls, run_tools, files, shell=shell, can_ask=bool(self.ask),
                                        sessions=sessions, session_id=session_id)
            report.dispatcher = dispatcher
            counter = await controlled(asyncio.to_thread(TokenCounter, config.tokenizer_encoding),
                                       config.request_timeout_seconds, "tokenizer_timeout")
            model_input = ModelInput(calls, counter, context, network, report.workspace, sessions, session_id)
            for turn in range(1, config.max_turns + 1):
                # 第二阶段：阈值以下保留全部未覆盖历史；达到 token 阈值后再累计摘要。
                check()
                dispatcher.turn = turn
                messages, schemas, input_tokens, final_response_only = await model_input.prepare(
                    turn, concise_recovery, run_tools, group_seq)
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
                dispatcher.require_budget(len(reply.tool_calls), "task")
                group = [message]
                if len(reply.tool_calls) > 1 and any(call.name == "ask_user" for call in reply.tool_calls):
                    # 提问必须独占一轮。混合批次逐项返回拒绝结果，避免等待回答前已产生部分副作用。
                    dispatcher.count += len(reply.tool_calls)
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
                    dispatcher.require_budget(sum(spec["type"] == "shell" for spec in checks), "verification")
                    attempt = len(report.history) + 1
                    self.phase("verifying")
                    store.emit("verification_started", attempt=attempt, turn=turn)
                    report.checks = []
                    batch = {"attempt": attempt, "turn": turn, "passed": None}
                    report.history.append(batch)
                    began = time.monotonic()
                    try:
                        await verify(checks, files, dispatcher.dispatch, check, store, report.checks)
                    finally:
                        batch.update(elapsed_ms=round((time.monotonic() - began) * 1000),
                                     checks=brief_evidence(report.checks))
                    passed = all(item["passed"] for item in report.checks)
                    batch["passed"] = passed
                    store.emit("verification_finished", attempt=attempt, passed=passed, checks=report.checks)
                    self.phase("running")
                    if passed:
                        outcome = (Status.COMPLETED, "configured_checks_passed", reply.content)
                        break
                    if (final_response_only or attempt >= config.max_verification_attempts
                            or not dispatcher.recovery.can_retry_checks(checks)):
                        outcome = (Status.VERIFICATION_FAILED, "configured_checks_failed", reply.content)
                        break
                    context.notices.append(repair_notice(report.checks))
                    continue
                if sessions:
                    if group_seq >= config.max_session_groups:
                        raise SessionError("session_group_limit")
                    # 先把整批调用登记为结果未知。中断时保留未决记录，后续运行不能据此重放工具。
                    await controlled(sessions.update(session_id, store.run_id,
                        pending=[{"call_id": call.id, "name": call.name, "outcome": "unknown"} for call in reply.tool_calls]),
                        3, "session_timeout")
                for call in reply.tool_calls:
                    # 顺序执行本轮工具，再将对应 tool_call_id 的反馈作为同组历史交回模型。
                    result = await dispatcher.dispatch(call)
                    group.append({"role": "tool", "tool_call_id": call.id,
                                     "content": json.dumps(result.wire(), ensure_ascii=False)})
                await save_group(group)
            else:
                raise Halt(Status.BUDGET_EXCEEDED, "turn_limit")
        except TerminationUnconfirmed:
            self.termination_unconfirmed = True
            return await finish(Status.FAILED, "process_termination_unconfirmed")
        except Halt as halt:
            return await finish(halt.status, halt.reason)
        except SessionError as error:
            report.sessions = None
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
