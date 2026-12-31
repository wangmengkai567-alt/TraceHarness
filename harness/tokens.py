"""Tokenize serialized request contents; provider-rendered usage remains separate."""
import json

import tiktoken

from .contracts import ModelError


class TokenCounter:
    # 编码器不可用时终止计量，避免用不同口径的估算值触发压缩。
    def __init__(self, encoding):
        try:
            self.encoding = tiktoken.get_encoding(encoding)
        except Exception:
            raise ModelError("tokenizer_unavailable") from None

    def measure(self, messages, tools) -> tuple[int, int]:
        # 本地按消息和工具声明的 JSON 估算输入，包含角色、规范、状态和工具参数。
        # 服务商的聊天模板可能不同，实际用量以响应中的 usage 为准。
        wire = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
        return len(self.encoding.encode(wire, disallowed_special=())), len(wire)
