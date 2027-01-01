"""One owned container per command. Never executes model commands on the host."""
from __future__ import annotations

import asyncio
import json
from itertools import count
import os
import re
from pathlib import Path

from .processes import run_process, TerminationUnconfirmed
from .files import FileError, digest
from .workspace import ordinary
from .store import utc_now
from .ownership import RunRootLock, locked_run_root

IMAGE = "harness-sandbox:1"
DOCKER = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe" if os.name == "nt" else "/usr/bin/docker"
PROJECT = "agent-harness"
VERSION = "1"
# 不同账号可在同一进程内拥有相同的运行编号。
CONTAINER_SEQUENCE = count(1)


class SandboxError(Exception):
    pass


class Sandbox:
    # 每次命令调用使用独立容器，异常退出后可按持久化记录核对归属。
    def __init__(self, store, workspace, rules=None, *, verifiers=None):
        self.store, self.workspace, self.rules = store, Path(workspace), rules
        self.records = []
        self.image = None
        self.blocked = False
        self.verifiers = verifiers or {}

    def verifier_path(self, name):
        expected = self.verifiers.get(name)
        if expected is None:
            raise SandboxError("verification_script_missing")
        try:
            path = ordinary(self.store.directory, "verifiers/" + name)
            with path.open("rb") as stream:
                raw = stream.read(expected["bytes"] + 1)
        except (FileError, OSError):
            raise SandboxError("verification_script_unavailable") from None
        if len(raw) != expected["bytes"] or digest(raw) != expected["sha256"]:
            raise SandboxError("verification_script_changed")
        return path

    async def call(self, *args, timeout=30, limit=262144, execution=False, audit=None):
        # 宿主仅调用固定路径的 Docker CLI，模型命令交给容器内的进程执行。
        emit = self.store.emit if audit is None else audit
        result = await run_process([DOCKER, *args], self.store.directory, timeout, limit,
                                   lambda kind, **data: emit("docker_cli_" + kind, **data))
        if not execution and (result["timed_out"] or result["truncated"]):
            raise SandboxError("docker_cli_timeout_or_output_limit")
        return result

    def save(self, record, state):
        record.update(state=state, updated_at=utc_now())
        self.store.write_json("sandbox.json", {"version": VERSION, "containers": self.records})
        self.store.emit("sandbox_state", **record)

    async def preflight(self):
        # 确认 Docker 引擎运行在 Linux 模式，检查本地镜像的版本标签，后续按镜像 ID 创建容器。
        if self.blocked:
            raise TerminationUnconfirmed()
        if self.image:
            return self.image
        info = await self.call("version", "--format", "{{.Server.Os}}")
        if info["exit_code"] or info["output"].strip() != "linux":
            raise SandboxError("docker_linux_engine_unavailable")
        info = await self.call("image", "inspect", IMAGE)
        if info["exit_code"]:
            raise SandboxError("sandbox_image_missing")
        image = json.loads(info["output"])[0]
        if (image["Config"].get("Labels") or {}).get("org.harness.sandbox.version") != VERSION:
            raise SandboxError("sandbox_image_untrusted")
        self.image = image["Id"]
        self.store.emit("sandbox_preflight", image=IMAGE, image_id=self.image)
        return self.image

    async def lookup(self, record, *, audit=None):
        # 先按名称定位容器，再核对归属标签。创建时若已取得容器 ID，也必须匹配。
        result = await self.call("container", "ls", "-a", "--no-trunc", "--filter",
                                 "name=^/" + record["name"] + "$", "--format", "{{.ID}}", audit=audit)
        if result["exit_code"]:
            raise SandboxError("docker_inventory_failed")
        ids = result["output"].split()
        if not ids:
            return None
        if len(ids) != 1:
            raise SandboxError("container_identity_ambiguous")
        result = await self.call("inspect", ids[0], audit=audit)
        if result["exit_code"]:
            raise SandboxError("container_inspect_failed")
        info = json.loads(result["output"])[0]
        labels = info["Config"].get("Labels") or {}
        if (info["Name"] != "/" + record["name"] or any(labels.get(k) != v for k, v in record["labels"].items())
                or (record.get("id") and info["Id"] != record["id"])):
            raise SandboxError("container_ownership_mismatch")
        return info

    async def cleanup(self, record):
        # 删除后再次查询。无法确认容器消失或无法保存清理记录时，阻止后续命令执行。
        audit_error = None

        def audit(kind, **data):
            # CLI 进程事件写入失败也必须继续核验归属、删除容器并复查。
            nonlocal audit_error
            try:
                self.store.emit(kind, **data)
            except OSError as error:
                audit_error = error

        try:
            try:
                self.save(record, "cleaning")
            except OSError as error:
                audit_error = error
            info = await self.lookup(record, audit=audit)
            if info:
                result = await self.call("rm", "--force", info["Id"], audit=audit)
                if result["exit_code"]:
                    raise SandboxError("container_remove_failed")
            if await self.lookup(record, audit=audit) is not None:
                raise SandboxError("container_still_present")
        except BaseException:
            self.blocked = True
            try:
                self.save(record, "cleanup_failed")
            except OSError as error:
                raise TerminationUnconfirmed() from error
            raise TerminationUnconfirmed() from None
        try:
            self.save(record, "removed")
            if audit_error is not None:
                raise audit_error
        except OSError as error:
            self.blocked = True
            raise TerminationUnconfirmed() from error

    async def execute(self, spec, output_limit):
        if self.blocked:
            raise TerminationUnconfirmed()
        script = spec.get("verification_script")
        verifier = self.verifier_path(script) if script else None
        name = f"harness-{self.store.run_id}-{os.getpid()}-{next(CONTAINER_SEQUENCE)}"
        # 完整记录目录参与归属标签，区分不同 runs_dir 中可能相同的运行编号。
        labels = {"org.harness.project": PROJECT, "org.harness.run": self.store.run_id,
                  "org.harness.call": spec["call_id"], "org.harness.owner": str(self.store.directory.resolve())}
        record = {"name": name, "labels": labels, "id": None, "spec": spec}
        self.records.append(record)
        self.save(record, "creating")
        # 创建前先写入名称和标签。即使未收到容器 ID，恢复时仍能核对归属。
        args = ["create", "--pull=never", "--name", name, "--network=none", "--read-only",
                "--user", "10001:10001", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=64",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777", "--workdir=/workspace",
                "--mount", f"type=bind,source={self.workspace},target=/workspace"]
        readonly = {}
        if self.rules:
            readonly["/workspace/AGENTS.md"] = self.rules
        if verifier:
            readonly["/harness-check"] = verifier
        for target, source in readonly.items():
            args += ["--mount", f"type=bind,source={source},target={target},readonly"]
        for key, value in labels.items():
            args += ["--label", key + "=" + value]
        args += [spec["image_id"], *spec["argv"]]
        try:
            created = await self.call(*args)
            if created["exit_code"]:
                raise SandboxError("container_create_failed")
            identifier = created["output"].strip()
            if len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
                raise SandboxError("invalid_container_id")
            record["id"] = identifier
            self.save(record, "created")
            # 启动前从 Docker 回读容器配置，核对镜像、资源限制、挂载目标和权限。
            info = await self.lookup(record)
            host = info["HostConfig"]
            mounts = info["Mounts"]
            if (info["Image"] != spec["image_id"] or info["Config"]["User"] != "10001:10001"
                    or host["NetworkMode"] != "none" or not host["ReadonlyRootfs"]
                    or host["Privileged"] or host["PortBindings"] or host["Devices"]
                    or host["Memory"] != 512 * 1024 * 1024 or host["MemorySwap"] != 512 * 1024 * 1024
                    or host["NanoCpus"] != 1000000000 or host["PidsLimit"] != 64
                    or "ALL" not in host["CapDrop"] or "no-new-privileges" not in host["SecurityOpt"]
                    or len(mounts) != 1 + len(readonly)
                    or not any(m["Destination"] == "/workspace" and m["RW"] for m in mounts)
                    or {m["Destination"] for m in mounts if m["Type"] == "bind" and not m["RW"]} != set(readonly)):
                raise SandboxError("container_restrictions_mismatch")
            if script:
                self.verifier_path(script)
            self.save(record, "running")
            data = await self.call("start", "--attach", identifier, timeout=spec["timeout_seconds"], limit=output_limit, execution=True)
            inspected = await self.lookup(record)
            if inspected["State"]["Running"] and not data["timed_out"]:
                raise SandboxError("container_unexpectedly_running")
            data["exit_code"] = None if inspected["State"]["Running"] else inspected["State"]["ExitCode"]
            # 命令退出码取自容器状态。超时后容器若仍在运行，退出码保持未知。
            data["oom_killed"] = inspected["State"].get("OOMKilled", False)
            data["container_id"] = identifier
            return data
        finally:
            # 清理单独使用 Docker 调用时限。外层收到取消时，先等清理任务结束再传播取消。
            cleanup = asyncio.create_task(self.cleanup(record))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise


async def recover(root, *, root_lock: RunRootLock | None = None):
    """未取得目录独占权时，不扫描记录或操作任何容器。"""
    with locked_run_root(root, root_lock) as owner:
        await _recover(owner.root)


async def _recover(root):
    """Reconcile only recorded names with all ownership labels. Never resume commands."""
    # 中断可能发生在创建和清理的任一阶段，只有已确认移除的记录可以跳过。
    from .store import RunStore, RUN_ID
    for folder in Path(root).iterdir():
        if (not RUN_ID.fullmatch(folder.name) or folder.is_symlink() or folder.is_junction()
                or not folder.is_dir()):
            continue
        path = folder / "sandbox.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("containers"), list):
            raise TerminationUnconfirmed()
        pending = [record for record in data["containers"] if record["state"] != "removed"]
        if not pending:
            continue
        # 沿用原运行的事件序号写入清理记录，避免分配新的运行编号。
        store = object.__new__(RunStore)
        store.directory, store.run_id, store.secrets = folder, folder.name, ()
        events = (folder / "events.jsonl").read_bytes()
        sequence = 0
        for line in events.splitlines():
            try:
                sequence = max(sequence, json.loads(line)["sequence"])
            except ValueError:
                continue
        store.sequence = sequence
        sandbox = Sandbox(store, folder / "workspace")
        sandbox.records = data["containers"]
        for record in pending:
            expected = {"org.harness.project": PROJECT, "org.harness.run": folder.name,
                        "org.harness.call": record["spec"]["call_id"], "org.harness.owner": str(folder.resolve())}
            if record["labels"] != expected or not re.fullmatch("harness-" + folder.name + r"-\d+-\d+", record["name"]):
                raise TerminationUnconfirmed()
            if events and not events.endswith(b"\n"):
                with (folder / "events.jsonl").open("ab") as stream:
                    stream.write(b"\n")
                events += b"\n"
            await sandbox.cleanup(record)
