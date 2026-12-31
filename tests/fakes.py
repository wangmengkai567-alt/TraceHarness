"""Test-only responses for deterministic error and transport checks; not a runtime provider."""
import asyncio
import copy
import json

from harness.contracts import ModelError, ModelReply, ToolCall


TOOL_LOOP_TASK = "Use tools to add 47 and 58, multiply the returned value by 3, and report the result."


class ScriptModel:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []

    async def complete(self, messages, tools):
        self.requests.append(copy.deepcopy(messages))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class SlowModel:
    def __init__(self):
        self.entered = asyncio.Event()
        self.stopped = asyncio.Event()

    async def complete(self, messages, tools):
        self.entered.set()
        try:
            await asyncio.sleep(10)
        finally:
            self.stopped.set()


def action(name, args, id):
    return ModelReply(tool_calls=(ToolCall(str(id), name, json.dumps(args)),), finish_reason="tool_calls")


def plan(status="in_progress"):
    return {"steps": [{"id": "summary", "goal": "Write sourced summary", "status": status,
                       "completion_condition": "summary.txt contains source and 42"}], "reason": "advance"}


def add_call(a=47, b=58):
    return action("add_integers", {"a": a, "b": b}, "lookup")


class ToolLoopFake:
    async def complete(self, messages, tools):
        results = [message for message in messages if message["role"] == "tool"]
        if not results:
            return ModelReply(tool_calls=(ToolCall("test_add", "add_integers", '{"a":47,"b":58}'),),
                              finish_reason="tool_calls")
        result = json.loads(results[-1]["content"])
        if not result["ok"] or result["truncated"]:
            raise ModelError("test_tool_failed")
        if len(results) == 1:
            arguments = json.dumps({"a": result["data"]["value"], "b": 3})
            return ModelReply(tool_calls=(ToolCall("test_multiply", "multiply_integers", arguments),),
                              finish_reason="tool_calls")
        return ModelReply(content=str(result["data"]["value"]))
