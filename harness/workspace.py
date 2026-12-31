"""Explicit input copies and bounded, byte-based end-of-run manifests."""
from __future__ import annotations

import os
import stat
import time
import hashlib
from pathlib import Path, PurePosixPath, PureWindowsPath

from .files import FileError, digest

DIFF_BYTES = 256 * 1024
INPUT_FILES = 1000
INPUT_BYTES = 64 * 1024 * 1024
# 输出可超过输入规模，结束扫描单独限制条目数、字节数、深度和耗时。
SCAN_FILES = 10000
SCAN_BYTES = 256 * 1024 * 1024
SCAN_DEPTH = 32
SCAN_SECONDS = 10
EXCLUDED = {".git", ".venv", ".redis", ".memory", "runs", "__pycache__"}


def relative_name(value):
    # 输入统一采用正斜杠相对路径，拒绝越级、盘符和 Windows 保留名称等歧义写法。
    if (not isinstance(value, str) or not value or "\\" in value or ":" in value
            or "\0" in value or value.startswith("/")
            or any(ord(c) < 32 for c in value)
            or any(p in {"", ".", ".."} or p.endswith((".", " ")) or PureWindowsPath(p).is_reserved()
                   for p in value.split("/"))):
        raise FileError("invalid_input_path")
    return PurePosixPath(value).as_posix()


def ordinary(root, name):
    """Reject every link component, junction, special file and hard-link alias."""
    # 逐级检查路径组件，避免漏掉指向工作副本内部的链接或目录联接。
    name = relative_name(name)
    path = root / name
    for part in (path, *path.parents):
        if part == root:
            break
        try:
            info = part.lstat()
        except FileNotFoundError:
            raise FileError("input_file_missing") from None
        if stat.S_ISLNK(info.st_mode) or (os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise FileError("workspace_link_rejected")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise FileError("workspace_special_file")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise FileError("workspace_hardlink_rejected")
    if not path.resolve().is_relative_to(root.resolve()):
        raise FileError("path_outside_workspace")
    return path


def input_names(source, names, *, uploads=None):
    # 根目录的 AGENTS.md 存在时自动纳入。显式输入也必须通过 .env 前缀和排除目录检查。
    if any(part.casefold() in {".redis", ".memory"} for part in source.resolve().parts):
        raise FileError("input_file_excluded")
    if not isinstance(names, list) or len(names) > INPUT_FILES:
        raise FileError("input_files_must_be_explicit_list")
    uploads = uploads or {}
    for name in uploads:
        if ("/" in name or name.casefold() == "agents.md" or len(name.encode("utf-8")) > 255
                or any(c in name for c in '<>"|?*')):
            raise FileError("invalid_attachment_name")
    result = []
    total = 0
    for name in names:
        name = relative_name(name)
        if name.casefold() == "agents.md":
            name = "AGENTS.md"
        if any(p.casefold() in EXCLUDED or p.casefold().startswith(".env") for p in name.split("/")):
            raise FileError("input_file_excluded")
        if name in result or any(n.casefold() == name.casefold() for n in result):
            raise FileError("duplicate_input_file")
        result.append(name)
    if (source / "AGENTS.md").exists() or (source / "AGENTS.md").is_symlink():
        if "AGENTS.md" not in result:
            result.append("AGENTS.md")
    if len(result) > INPUT_FILES:
        raise FileError("input_file_limit")
    # 附件只占用副本中的文件名，不能与同批材料中的子目录冲突。
    attached = {name.casefold() for name in uploads}
    for name in result:
        if name in uploads:
            total += len(uploads[name])
        else:
            if name.partition("/")[0].casefold() in attached:
                raise FileError("duplicate_input_file")
            path = ordinary(source, name)
            if not path.is_file():
                raise FileError("input_must_be_regular_file")
            total += path.stat().st_size
        if total > INPUT_BYTES:
            raise FileError("input_byte_limit")
    return result


class Workspace:
    # 工作副本与原目录隔离。普通输入的指纹用于比对产物，验收脚本的指纹单独用于执行前复核。
    def __init__(self, source, names, store, *, verification_scripts=(), uploads=None):
        self.store = store
        self.source = source
        self.root = store.directory / "workspace"
        self.root.mkdir()
        self.baseline = {}
        self.verifiers = {}
        self.final_files = {}
        self.rules = None
        total = 0
        uploads = uploads or {}
        names = input_names(source, names, uploads=uploads)
        if not set(verification_scripts).issubset(names):
            raise FileError("verification_script_missing")
        for name in names:
            if name in uploads:
                raw = uploads[name]
            else:
                path = ordinary(source, name)
                with path.open("rb") as stream:
                    raw = stream.read(INPUT_BYTES - total + 1)
            total += len(raw)
            if total > INPUT_BYTES:
                raise FileError("input_byte_limit")
            # 验收脚本只写到工作副本之外，普通文件工具和任务容器均不可见。
            private = name in verification_scripts
            if private and len(raw) > 1024 * 1024:
                raise FileError("verification_script_too_large")
            destination = (store.directory / "verifiers" if private else self.root) / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
            # 原文存放在执行目录之外，不挂载给工具，也不复制私有验收脚本。
            if not private and len(raw) <= DIFF_BYTES:
                original = store.directory / "originals" / name
                original.parent.mkdir(parents=True, exist_ok=True)
                original.write_bytes(raw)
            index = self.verifiers if private else self.baseline
            index[name] = {"sha256": digest(raw), "bytes": len(raw)}
            if name == "AGENTS.md":
                # 另存规范快照，供容器只读挂载，防止命令改写本次运行所用的规则。
                self.rules = store.directory / "rules.frozen"
                self.rules.write_bytes(raw)
        self.manifest = {"source": str(source), "workspace": str(self.root),
                         "inputs": self.baseline | self.verifiers,
                         "changes": [], "complete": False,
                         "errors": ["run_not_finished"]}
        if self.verifiers:
            self.manifest["verification_scripts"] = list(self.verifiers)
        self.store.write_json("workspace_manifest.json", self.manifest)
        self.store.emit("workspace_prepared", **self.manifest)

    def collect(self, stopped=True):
        # 进程可能仍在写入时跳过扫描，避免把中间状态记作最终产物。
        seen, changes, errors = {}, [], []
        reserved = {os.path.normcase(name) for name in self.verifiers}
        started, total, count = time.monotonic(), 0, 0
        if not stopped:
            errors.append("process_termination_unconfirmed")
        else:
            try:
                pending = [(self.root, 0)]
                while pending:
                    directory, depth = pending.pop()
                    if depth > SCAN_DEPTH:
                        raise FileError("scan_depth_limit")
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            count += 1
                            if count > SCAN_FILES or time.monotonic() - started > SCAN_SECONDS:
                                raise FileError("scan_limit")
                            name = Path(entry.path).relative_to(self.root).as_posix()
                            if os.path.normcase(name) in reserved:
                                raise FileError("verification_script_shadowed")
                            path = ordinary(self.root, name)
                            if path.is_dir():
                                pending.append((path, depth + 1))
                                continue
                            size = path.stat().st_size
                            if total + size > SCAN_BYTES:
                                raise FileError("scan_byte_limit")
                            # 分块计算哈希，每块都核对实际读取量和耗时，避免文件增长绕过扫描上限。
                            h = hashlib.sha256()
                            size = 0
                            with path.open("rb") as stream:
                                while chunk := stream.read(65536):
                                    size += len(chunk)
                                    total += len(chunk)
                                    if total > SCAN_BYTES or time.monotonic() - started > SCAN_SECONDS:
                                        raise FileError("scan_limit")
                                    h.update(chunk)
                            seen[name] = {"sha256": h.hexdigest(), "bytes": size}
            except (OSError, FileError) as error:
                errors.append(str(error) if isinstance(error, FileError) else "scan_access_error")
        for name, value in seen.items():
            old = self.baseline.get(name)
            if old != value:
                changes.append({"path": name, "change": "modified" if old else "added",
                                "before_sha256": old["sha256"] if old else None,
                                "sha256": value["sha256"], "bytes": value["bytes"]})
        if not errors:
            # 只有扫描完整时才能判定删除，否则未发现的文件可能只是尚未遍历到。
            for name, old in self.baseline.items():
                if name not in seen:
                    changes.append({"path": name, "change": "deleted", "before_sha256": old["sha256"],
                                    "sha256": None, "bytes": None})
        for change in changes:
            if self.baseline.get(change["path"], {}).get("bytes", 0) > DIFF_BYTES:
                change["diff_unavailable"] = "diff_size"
        self.final_files = {os.path.normcase(name): value for name, value in seen.items()}
        self.manifest.update(changes=changes, complete=not errors, errors=errors)
        self.store.write_json("workspace_manifest.json", self.manifest)
        self.store.emit("workspace_collected", **self.manifest)
        return self.manifest
