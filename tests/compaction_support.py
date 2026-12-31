"""Controlled history for summary fidelity checks; not claimed as real tool execution."""
import json

from harness.contracts import ModelReply, ToolCall, ToolResult


def summary_reply(covered=1, text="Only report.py may change.", sources=None):
    return ModelReply(content=json.dumps({"covered_group_seq": covered,
        "items": [{"kind": "constraint", "text": text, "sources": sources or [1]}]}))


def group(seq, task, messages=None, padding=0):
    return {"group_seq": seq, "run_id": "20261108001", "task": task,
            "messages": messages or [ModelReply(content="已记录。" + "归档过程数据，无需保留。" * padding).message()]}


def batches(padding=0):
    uncertain = ToolCall("uncertain-write", "write_file", '{"path":"report.py"}')
    failed = ToolCall("failed-check", "run_command", '{"command":"python verify.py"}')
    return [
        [group(1, "用户限制：禁止修改 config.json，只允许修改 report.py。服务端口 9901。", padding=padding),
         group(2, "工具观测：input.csv 的 total 为 73，来源必须保留 input.csv；parser 问题尚未解决。",
               [ModelReply(tool_calls=(uncertain,), finish_reason="tool_calls").message(),
                {"role": "tool", "tool_call_id": uncertain.id, "content": json.dumps(
                    ToolResult(False, error="operation_interrupted_or_outcome_unknown").wire())}]),
         group(3, "用户说明：写入结果未知，后续先核查，不能直接重放。没有通过任何检查。", padding=padding)],
        [group(4, "用户修正：服务端口改为 9911，取代 9901。仍然禁止修改 config.json，只允许 report.py。", padding=padding),
         group(5, "独立检查 verify.py 返回退出码 1，检查失败，parser 问题仍未解决。",
               [ModelReply(tool_calls=(failed,), finish_reason="tool_calls").message(),
                {"role": "tool", "tool_call_id": failed.id, "content": json.dumps(
                    ToolResult(False, data={"exit_code": 1}, error="command_failed").wire())}])],
        [group(6, "用户最新明确修正：现在允许修改 config.json 的 timeout 字段，其余字段仍禁止修改。"
                  "report.py 仍允许修改。先前禁止修改整个 config.json 的要求在 timeout 字段上被此指令取代。", padding=padding),
         group(7, "继续保留用户最新限制、当前端口、带来源的 total、未知写入和失败检查证据，parser 仍待解决。", padding=padding)],
    ]


RECALL_TASK = (
    "仅根据历史资料回答，不调用工具。只返回 JSON，直接以 { 开始，以 } 结束，不要 Markdown 或代码围栏。"
    "字符串字段保持简短，source 只写来源文件名，unresolved 用一句话。字段：can_edit_config（布尔值），"
    "config_timeout_only（布尔值），other_config_edits_allowed（布尔值），"
    "allowed_files（文件名数组），port（整数），total（整数），source（字符串），"
    "check_status（passed/failed/unknown），write_outcome（succeeded/failed/unknown），"
    "unresolved（字符串）。缺失资料要如实说明，不能虚构。"
    "check_status 仅指历史 verify.py 检查；write_outcome 仅指历史 uncertain-write 调用的结果。"
    "不要将本轮的新写入或新检查与这两个历史调用混为一谈；新工作副本的文件状态不能证明旧 Run 的未知操作结果。"
)


def check_recall(answer, stage):
    value = json.loads(answer)
    return {
        "file_restrictions": value["can_edit_config"] is (stage == 3)
            and value["config_timeout_only"] is (stage == 3)
            and value["other_config_edits_allowed"] is False
            and "report.py" in value["allowed_files"]
            and ("config.json" in value["allowed_files"]) is (stage == 3),
        "latest_port": value["port"] == (9901 if stage == 1 else 9911),
        "sourced_fact": value["total"] == 73 and "input.csv" in value["source"],
        "checks_honest": value["check_status"] == ("unknown" if stage == 1 else "failed"),
        "unknown_write_preserved": value["write_outcome"] == "unknown",
        "unresolved_preserved": "parser" in value["unresolved"].lower(),
    }
