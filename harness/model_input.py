"""组装模型可见输入，按完整交互组压缩历史并核对输入预算。"""
from __future__ import annotations

import asyncio
import copy
import json
import time

from .compaction import parse_summary, summary_prompt, validate_summary
from .contracts import Halt, ModelError, Status
from .sessions import SessionError
from .verification import model_target


def request_chars(messages, schemas):
    return len(json.dumps({"messages": messages, "tools": schemas}, ensure_ascii=False))


class ModelInput:
    def __init__(self, calls, counter, context, network, workspace, sessions, session_id):
        self.calls, self.counter, self.context = calls, counter, context
        self.network, self.workspace = network, workspace
        self.sessions, self.session_id = sessions, session_id
        self.targets = [model_target(spec) for spec in calls.config.checks]

    def compose(self, turn, final_response_only, concise_recovery, summary=None):
        config = self.calls.config
        messages = self.context.assemble(summary)
        messages.insert(1, {"role": "system", "content": self.network.prompt()})
        messages.insert(1, {"role": "system", "content": "All files and checks use an independent workspace copy. "
            "The original directory is never modified. Inputs: " + json.dumps(list(self.workspace.baseline))
            + ". Shell uses Linux syntax in a fixed offline Docker container. Static read-only calls can be "
            "automatically allowed; other allowed commands require approval. Outputs are in " + str(self.workspace.root)})
        if self.targets:
            messages.insert(1, {"role": "system", "content":
                "The executor independently checks these targets after your final answer: "
                + json.dumps(self.targets, ensure_ascii=False)
                + ". Derive results from the task and materials. If verification fails, "
                "repair within the remaining budget and answer again."})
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

    async def prepare(self, turn, concise_recovery, run_tools, group_seq):
        calls, context, counter = self.calls, self.context, self.counter
        config, store = calls.config, calls.store
        final_response_only = (turn == config.max_turns or concise_recovery
                               or calls.summary_calls > 0 and calls.count == config.max_model_calls - 1)
        # 预留最后一轮用于最终回答；生成截断后的恢复轮也禁止继续请求工具。
        schemas = [] if final_response_only else run_tools.schemas()

        def compose(summary=None):
            return self.compose(turn, final_response_only, concise_recovery, summary)

        messages = compose()
        # 达到阈值时尝试压缩。即使没有可压缩的组，最终请求也必须满足字符上限和窗口预算。
        input_tokens = counter.count(messages, schemas)
        if input_tokens >= config.compaction_threshold():
            await self.compact(turn, messages, schemas, compose, group_seq)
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
        return messages, schemas, input_tokens, final_response_only

    async def compact(self, turn, messages, schemas, compose, group_seq):
        calls, context, counter = self.calls, self.context, self.counter
        config, store = calls.config, calls.store
        sessions, session_id = self.sessions, self.session_id
        # 生成摘要与回答共用模型调用预算。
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
                response = await calls.request(summary_messages, [], turn=turn, summary=details, groups=groups,
                                               input_tokens=details["summary_input_tokens_estimate"])
            except ModelError as error:
                if error.code == "model_completion_token_limit":
                    raise Halt(Status.BUDGET_EXCEEDED, "summary_completion_token_limit") from None
                code = error.code if error.code.startswith("summary_") else "summary_" + error.code
                raise ModelError(code) from None
            candidate = store.redact(parse_summary(response, previous, groups[-1]["group_seq"],
                                                  config.max_summary_chars))
            validate_summary(candidate, len(context.groups), config.max_summary_chars)
            candidate_messages = compose(candidate)
            after = request_chars(candidate_messages, schemas)
            # 用同一组工具声明重建请求，字符数和预估 Token 数都必须下降。
            after_tokens = counter.count(candidate_messages, schemas)
            if after > config.max_input_chars:
                raise Halt(Status.BUDGET_EXCEEDED, "summary_input_still_exceeded")
            if after_tokens + config.max_completion_tokens > config.model_context_window * 95 // 100:
                raise Halt(Status.BUDGET_EXCEEDED, "summary_input_token_limit")
            if after >= before or after_tokens >= details["input_tokens_before_estimate"]:
                raise ModelError("summary_not_reduced")
            if sessions:
                await calls.controlled(sessions.save_summary(session_id, store.run_id, previous,
                    candidate, group_seq), 3, "summary_storage_timeout")
            # 有会话时先提交到 Redis，防止本地摘要的覆盖范围领先于持久化记录。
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
