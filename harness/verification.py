"""独立验收：只有操作者配置的检查能作为执行器的验证证据。

模型给出最终回答后由 Runner 调用本模块；失败证据会反馈给模型供其修正。
检查全部通过只证明这些检查条件成立，不表示所有需求均已覆盖。
"""
from __future__ import annotations

import copy
import json
import math
import re
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from .command_policy import verification_command
from .contracts import ToolCall
from .files import FileError
from .workspace import relative_name


FILE_CHECKS = ("file_contains", "json_value")


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def _parse_json(text):
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                          parse_int=Decimal, parse_float=Decimal)
    except (RecursionError, InvalidOperation, ValueError) as exc:
        raise ValueError("invalid JSON") from exc


def _match_json(content, spec):
    try:
        actual = _parse_json(content)
    except ValueError:
        return "invalid_json_document"
    for token in spec["pointer"].split("/")[1:]:
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(actual, dict) and key in actual:
            actual = actual[key]
        elif (isinstance(actual, list) and re.fullmatch(r"0|[1-9][0-9]*", key)
              and int(key) < len(actual)):
            actual = actual[int(key)]
        else:
            return "json_pointer_missing"
    expected = _parse_json(spec["text"])
    # Python 中 True == 1，JSON 布尔和数字必须分别判断。
    if type(actual) is not type(expected) or actual != expected:
        return "json_value_mismatch"
    return None


def validate_checks(checks, shell_timeout):
    # 启动前验证检查结构、唯一 ID、工作目录相对路径，以及命令和时限是否合法。
    # 单项命令时限不能超过 shell_timeout，执行时还受本次运行剩余时间限制。
    if not isinstance(checks, list) or len(checks) > 20:
        raise ValueError("checks must be a list of at most 20 checks")
    ids = set()
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not check["id"].strip():
            raise ValueError("each check requires a nonempty id")
        if check["id"] in ids or len(check["id"]) > 100:
            raise ValueError("check ids must be unique and at most 100 characters")
        ids.add(check["id"])
        if check.get("type") in FILE_CHECKS:
            fields = {"id", "type", "path", "text"}
            if check["type"] == "json_value":
                fields.add("pointer")
            if set(check) != fields:
                raise ValueError("invalid file check fields")
            try:
                relative_name(check["path"])
            except FileError as exc:
                raise ValueError("check path must be relative to workspace") from exc
            if not isinstance(check["text"], str) or not check["text"] or len(check["text"]) > 4000:
                raise ValueError("check text must contain 1 to 4000 characters")
            if check["type"] == "json_value":
                pointer = check["pointer"]
                if (not isinstance(pointer, str) or len(pointer) > 512
                        or pointer and not pointer.startswith("/") or re.search(r"~(?![01])", pointer)):
                    raise ValueError("invalid JSON pointer")
                if isinstance(_parse_json(check["text"]), (dict, list)):
                    raise ValueError("expected JSON value must be a scalar")
        elif check.get("type") == "shell":
            if set(check) != {"id", "type", "command", "timeout_seconds"}:
                raise ValueError("shell check requires id, type, command and timeout_seconds")
            cmd, timeout = check["command"], check["timeout_seconds"]
            if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 8000 or "\0" in cmd:
                raise ValueError("invalid check command")
            verification_command(cmd)
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= shell_timeout:
                raise ValueError("check timeout must be positive and within shell_timeout_seconds")
        else:
            raise ValueError("check type must be file_contains, json_value or shell")


def combine_checks(config, extra):
    """每次运行只接受额外文件条件。服务级检查和命令始终由启动配置决定。"""
    if not isinstance(extra, list):
        raise ValueError("invalid_task_checks")
    combined = copy.deepcopy(config.checks) + extra
    validate_checks(combined, config.shell_timeout_seconds)
    if any(spec["type"] not in FILE_CHECKS for spec in extra):
        raise ValueError("invalid_task_checks")
    return combined


def verification_scripts(checks):
    scripts = set()
    for spec in checks:
        if spec["type"] == "shell":
            script, _ = verification_command(spec["command"])
            if script:
                scripts.add(script)
    return scripts


def model_target(spec):
    # 明确列出允许进入模型上下文的字段。ID、预期值、命令及输出均只供本地复核。
    return {key: spec[key] for key in ("type", "path", "pointer") if key in spec}


def repair_notice(evidence):
    failures = []
    for item in evidence:
        if item["passed"]:
            continue
        target = model_target(item)
        target["error"] = item["result"]["error"] if item["type"] == "shell" else item["error"]
        failures.append(target)
    return {"role": "user", "content": "Executor verification failed. Recheck the task and inputs, "
            "correct the work and plan if possible, then give a new final answer. Failed checks: "
            + json.dumps(failures, ensure_ascii=False)}


async def verify(checks, files, dispatch, check_budget, store, evidence):
    # 验收命令可能改写产物，先执行全部命令，再检查工作副本中的最终文件。
    # 每项开始前核对预算并记为 running，便于中断后识别尚未完成的检查。
    for spec in sorted(checks, key=lambda entry: entry["type"] != "shell"):
        check_budget()
        item = {"id": spec["id"], **model_target(spec), "passed": False, "status": "running"}
        evidence.append(item)
        store.emit("check_started", check=spec)
        if spec["type"] == "shell":
            # 验收命令也走常规工具分发、预算及命令策略，每次生成新调用 ID。
            call = ToolCall("check-" + uuid4().hex, "run_command", json.dumps({
                "command": spec["command"], "timeout_seconds": spec["timeout_seconds"]}))
            result = await dispatch(call, purpose="verification")
            item.update(call_id=call.id, result=result.wire(), passed=result.ok)
        else:
            try:
                # 文件包含检查直接读取当前文件，并记录哈希和字节数，不依赖模型自述。
                observed = files.read(spec["path"])
                item.update(sha256=observed["sha256"], bytes=observed["bytes"])
                if spec["type"] == "json_value":
                    failure = _match_json(observed["content"], spec)
                else:
                    failure = None if spec["text"] in observed["content"] else "required_text_missing"
                item["passed"] = failure is None
                if failure:
                    item["error"] = failure
            except FileError as error:
                item["error"] = str(error)
            except (OSError, ValueError, RuntimeError):
                item["error"] = "check_file_access_error"
        check_budget()
        item["status"] = "finished"
        # 没有通过的检查也记录 finished；执行结束和检查通过是两个不同字段。
        store.emit("check_finished", **item)
    return evidence


def brief_evidence(evidence):
    """保留各轮判定和证据索引。完整命令输出只在事件及最后一批明细中保存。"""
    rows = []
    for item in evidence:
        if item["status"] == "running":
            item.update(status="interrupted", passed=False, error="check_interrupted")
        row = {key: value for key, value in item.items() if key != "result"}
        if "result" in item:
            row["error"] = item["result"]["error"]
        rows.append(row)
    return rows
