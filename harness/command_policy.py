"""A deliberately narrow static allow set; complex shell syntax requires approval."""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from .files import FileError
from .workspace import ordinary, relative_name

VERSION = "1"
# 自动放行时直接执行固定路径的程序，跳过 Shell 展开和 PATH 查找。
BINARIES = {name: "/usr/bin/" + name for name in ("pwd", "ls", "cat", "head", "wc")}


def verification_command(command):
    """验收只接受能确定执行入口的单条命令，绝不从工作副本动态选择脚本。"""
    if any(c in command for c in "\r\n\0|&;<>()$`*?[]{}"):
        raise ValueError("verification requires a single literal command")
    words = shlex.split(command)
    if not words:
        raise ValueError("empty verification command")
    program, *args = words
    if program in {"python", "python3", "sh"}:
        python = program != "sh"
        if not args or args[0].startswith("-") or not args[0].endswith(".py" if python else ".sh"):
            raise ValueError("verification requires a Python or shell script input")
        try:
            script = relative_name(args[0].removeprefix("./"))
        except FileError as exc:
            raise ValueError("invalid verification script path") from exc
        # Python 隔离模式禁止工作目录中的同名模块覆盖标准库。
        interpreter = ["/usr/local/bin/python", "-I", "-B"] if python else ["/bin/sh"]
        return script, [*interpreter, "/harness-check", *args[1:]]
    if program in {*BINARIES, "test", "echo", "true", "false", "grep", "diff", "cmp"}:
        return None, ["/usr/bin/" + program, *args]
    raise ValueError("unsupported verification command")


def classify(command, root):
    # 默认要求审批。只有程序、选项和路径都符合静态规则时才自动放行。
    decision = {"decision": "require_approval", "reason": "unrecognized_or_effectful_command", "rule_version": VERSION}
    # 先排除管道、重定向和变量展开，避免只审查复合命令中的一部分。
    if not re.fullmatch(r"[A-Za-z0-9_./ '" + '"' + r"\-]+", command):
        return decision
    try:
        words = shlex.split(command)
        if not words:
            return {**decision, "decision": "deny", "reason": "empty_command"}
        name = words[0]
        if name not in BINARIES and name not in BINARIES.values():
            return decision
        name = name.rsplit("/", 1)[-1]
        args = words[1:]
        paths = []
        if name == "pwd":
            if args:
                return decision
        elif name == "head":
            if len(args) < 3 or args[0] != "-n" or not args[1].isdigit() or not 1 <= int(args[1]) <= 200:
                return decision
            paths = args[2:]
        else:
            flags = {"ls": {"-a", "-l", "-h"}, "wc": {"-l", "-w", "-c"}, "cat": set()}[name]
            for arg in args:
                if arg.startswith("-"):
                    if arg not in flags or paths:
                        return decision
                else:
                    paths.append(arg)
            if name in {"cat", "wc"} and not paths:
                return decision
        for value in paths:
            # ls 可列目录，其他命令的路径参数必须指向工作副本内的普通文件。
            if value == "." and name == "ls":
                continue
            path = ordinary(Path(root), value)
            if name != "ls" and not path.is_file():
                return decision
        return {"decision": "allow", "reason": "static_read_only", "rule_version": VERSION,
                "argv": [BINARIES[name], *args]}
    except (ValueError, FileError, OSError):
        return {**decision, "decision": "deny", "reason": "invalid_or_unauthorized_path"}
