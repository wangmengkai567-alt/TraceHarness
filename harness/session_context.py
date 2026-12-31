"""手动压缩仅处理空闲会话的历史消息。最近一次实际请求计量单独展示。"""
import asyncio

from .compaction import parse_summary, summary_prompt, validate_summary
from .context import history_messages
from .contracts import ModelError
from .model_input import request_chars
from .sessions import SessionError
from .store import redact_text
from .tokens import TokenCounter


class SessionContext:
    def __init__(self, doc, config, memory):
        self.config = config
        self.doc, stale = memory.filter_history(doc, doc["project"])
        if stale:
            raise SessionError("session_memory_changed")
        self.counter = TokenCounter(config.tokenizer_encoding)
        self.previous = doc["summary"]
        groups = self.doc["groups"]
        start = self.previous["covered_group_seq"]
        self.eligible = groups[start:max(start, len(groups) - config.recent_history_turns)]
        self.before = self.measure(self.previous)

    def measure(self, summary):
        messages, _ = history_messages(self.doc["groups"], summary)
        if not messages:
            return 0, 0
        return self.counter.count(messages, []), request_chars(messages, [])

    def info(self):
        last = self.doc["last_run"]
        return {"revision": self.doc["revision"], "summary": self.previous,
                "history_tokens": self.before[0], "group_count": len(self.doc["groups"]),
                "eligible": len(self.eligible), "recent": self.config.recent_history_turns,
                "busy": bool(last and (last["status"] == "running" or last["pending"]))}

    def check_size(self, tokens, chars):
        if chars > self.config.max_input_chars:
            raise ModelError("summary_input_char_limit")
        if tokens + self.config.max_completion_tokens > self.config.model_context_window * 95 // 100:
            raise ModelError("summary_input_token_limit")

    async def compress(self, model, secrets, sessions, memory):
        if self.info()["busy"]:
            raise SessionError("session_run_active")
        if not self.eligible:
            raise SessionError("session_nothing_to_compact")
        config = self.config
        prompt = summary_prompt(self.previous, self.eligible, config.max_summary_chars)
        self.check_size(self.counter.count(prompt, []), request_chars(prompt, []))
        async with asyncio.timeout(config.request_timeout_seconds):
            reply = await model.complete(prompt, [])
        candidate = parse_summary(reply, self.previous, self.eligible[-1]["group_seq"], config.max_summary_chars)
        candidate["text"] = redact_text(candidate["text"], secrets)
        try:
            validate_summary(candidate, len(self.doc["groups"]), config.max_summary_chars)
        except (ValueError, TypeError, RecursionError):
            raise ModelError("summary_invalid_response") from None
        after = self.measure(candidate)
        self.check_size(*after)
        if after[0] >= self.before[0] or after[1] >= self.before[1]:
            raise ModelError("summary_not_reduced")
        if any(not memory.current(refs, self.doc["project"]) for refs in self.doc["memory_dependencies"].values()):
            raise SessionError("session_memory_changed")
        updated = await sessions.save_idle_summary(self.doc["session_id"], self.doc["revision"], candidate)
        return {**self.info(), "summary": candidate, "revision": updated["revision"], "eligible": 0,
                "before_tokens": self.before[0], "history_tokens": after[0], "usage": reply.usage}
