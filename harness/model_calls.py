"""每次运行共享的模型调用预算、重试策略及供应商用量记录。"""
from __future__ import annotations

import asyncio
import time

from .config import Config
from .contracts import Halt, ModelError, ModelReply, Status
from .models import Model, parse_reply
from .store import RunStore


class ModelCalls:
    """一次请求占一个序号。摘要、失败与重试同样占预算，缺失用量不补零。"""

    def __init__(self, config: Config, model: Model, store: RunStore, check, controlled, on_text=None):
        self.config, self.model, self.store = config, model, store
        self.check, self.controlled = check, controlled
        self.on_text = on_text
        self.records: list[dict] = []
        self.summary_calls = 0
        self.usage: dict[str, int] = {}
        self.answers: dict[str, str] = {}

    @property
    def count(self) -> int:
        return len(self.records)

    def report(self) -> dict:
        return {
            "model_calls": self.count, "summary_calls": self.summary_calls,
            "usage": self.usage, "model_requests": self.records,
            "usage_coverage": {key: sum(key in row["usage"] for row in self.records)
                               for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
        }

    def _require_budget(self, summarizing: bool) -> None:
        # 摘要的每次重试都要为最终回答留一次调用。
        if summarizing and self.config.max_model_calls - self.count < 2:
            raise Halt(Status.BUDGET_EXCEEDED, "summary_model_call_reserve")
        if self.count >= self.config.max_model_calls:
            raise Halt(Status.BUDGET_EXCEEDED, "model_call_limit")

    async def request(self, messages, tools, *, turn: int, input_tokens: int,
                      final: bool = False, summary: dict | None = None, groups=()) -> ModelReply:
        summarizing = summary is not None
        purpose = "summary" if summarizing else "model"
        for attempt in range(1, self.config.max_retries + 2):
            self.check()
            self._require_budget(summarizing)
            if summarizing:
                self.summary_calls += 1
            identity = {"model_call": self.count + 1, "turn": turn, "attempt": attempt}
            row = {**identity, "purpose": purpose, "input_tokens_estimate": input_tokens,
                   "usage": {}, "status": "interrupted"}
            self.records.append(row)
            details = summary if summarizing else {"final_response_only": final}
            self.store.emit(purpose + "_requested", **identity, **details, messages=messages)
            sources = (entry for group in groups for entry in group["messages"]) if summarizing else messages
            for entry in sources:
                call_id = entry.get("tool_call_id")
                if entry["role"] == "tool" and call_id in self.answers:
                    self.store.emit("user_answer_used", question_id=self.answers.pop(call_id),
                                    tool_call_id=call_id, model_call=self.count, turn=turn, purpose=purpose)
            try:
                reply = await self._complete(messages, tools, row)
            except ModelError as error:
                self.store.emit("summary_model_error" if summarizing else "model_error",
                                **identity, **details, code=error.code, retryable=error.retryable,
                                finish_reason=error.finish_reason, usage=error.usage,
                                elapsed_ms=row["elapsed_ms"], max_completion_tokens=self.config.max_completion_tokens)
                if not error.retryable or attempt > self.config.max_retries:
                    raise
                # 没有下一次请求额度时立即结束，避免空等退避时间或误报总超时。
                self._require_budget(summarizing)
                delay = self.config.retry_base_seconds * 2 ** (attempt - 1)
                self.store.emit(purpose + "_retry_scheduled", **identity, delay_seconds=delay)
                code = "summary_retry_timeout" if summarizing else "retry_wait_timeout"
                await self.controlled(asyncio.sleep(delay), delay + 1, code)
                continue
            self.store.emit(purpose + "_responded", **identity, **details, message=reply.message(),
                            usage=reply.usage, elapsed_ms=row["elapsed_ms"])
            return reply

    async def _complete(self, messages, tools, row) -> ModelReply:
        began = time.monotonic()
        try:
            options = {}
            if self.on_text is not None and row["purpose"] == "model":
                options["on_text"] = lambda part: self.on_text(row["model_call"], part)
            reply = await self.controlled(self.model.complete(messages, tools, **options),
                                          self.config.request_timeout_seconds, row["purpose"] + "_request_timeout")
            # 注入的适配器也必须满足同一协议。用量在业务层拒绝重复工具 ID 前入账。
            reply = parse_reply({"choices": [{"message": reply.message(), "finish_reason": reply.finish_reason}],
                                 "usage": reply.usage}, self.config)
            row.update(status="received", usage=reply.usage, finish_reason=reply.finish_reason)
            return reply
        except ModelError as error:
            row.update(status="error", code=error.code, usage=error.usage, finish_reason=error.finish_reason)
            raise
        finally:
            row["elapsed_ms"] = round((time.monotonic() - began) * 1000)
            for key, value in row["usage"].items():
                self.usage[key] = self.usage.get(key, 0) + value
