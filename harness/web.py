"""仅监听本机回环地址的 FastAPI 服务，同时提供页面、任务 API 和命令审批。

请求入口为 create_app，业务分发交给 RunManager，实际任务由 Runner 执行。
运行、审批与澄清状态由同一个 asyncio 事件循环管理；历史任务只读，不自动恢复。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field, replace
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .accounts import Accounts, Account, MAX_AGE
from .config import Config
from .diffs import artifact_diff
from .models import OpenAICompatibleModel
from .verification import combine_checks, verification_scripts
from .runner import Runner
from .store import RUN_ID_PATTERN, RunStore, delete_record, utc_now
from .profiles import ProfileError, Profiles
from .reports import compare_runs, conversation_turns, read_json, recent_runs, run_folder
from .navigation import Navigation
from .workspace import INPUT_BYTES, INPUT_FILES, input_names, ordinary
from .files import FileError, digest
from .sandbox import recover
from .processes import TerminationUnconfirmed
from .contracts import ModelError, ToolResult
from .clarification import MAX_ANSWER_CHARS
from .sessions import SESSION_ID, Sessions, SessionError
from .session_context import SessionContext
from .memory import Memory, MemoryError
from .ownership import RunRootError, RunRootLock
from urllib.parse import parse_qs, quote, urlsplit

STATIC = Path(__file__).with_name("static")
STATIC_FILES = {
    "/": ("index.html", "text/html"),
    "/horizon.svg": ("horizon.svg", "image/svg+xml"),
    "/style.css": ("style.css", "text/css"),
    **{f"/{name}.js": (f"{name}.js", "text/javascript")
       for name in ("app", "review", "settings", "workspaces", "sidebar", "conversation")},
}
WORKSPACES = Path.home() / "Harness Workspaces"
# 请求体限制按字节计算；事件分页和详情预览限制用于避免一次返回过多内容。
MAX_BODY = 131072
PAGE_SIZE = 50
DETAIL_LIMIT = 24000


class APIError(Exception):
    # 业务异常只携带 HTTP 状态码和安全错误码，由统一响应层转换为 JSON。
    def __init__(self, status: int, code: str):
        # 不把原始系统异常或模型服务响应直接带到网页中。
        self.status, self.code = status, code


def workspace_directory(value: str, boundary: Path | None = None) -> Path:
    try:
        candidate = Path(value)
        if boundary is not None and (not candidate.is_relative_to(boundary) or ".." in candidate.parts):
            raise APIError(403, "workspace_private_directory")
        path = candidate.resolve(strict=True)
        if boundary is not None and not path.is_relative_to(boundary):
            raise APIError(403, "workspace_private_directory")
        if not path.is_dir():
            raise ValueError
        return path
    except (OSError, ValueError, RuntimeError):
        raise APIError(400, "workspace_must_exist") from None


def pick_workspace(action: str, body: dict, boundary: Path | None = None) -> dict:
    root = boundary if boundary is not None else WORKSPACES
    if action == "create":
        name = body.get("name")
        if (set(body) != {"name"} or not isinstance(name, str) or not 1 <= len(name) <= 80
                or name != name.strip() or name.endswith(".") or PureWindowsPath(name).is_reserved()
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.casefold() in {".memory", ".redis"}):
            raise APIError(400, "invalid_workspace_name")
        try:
            root.mkdir(mode=0o700, exist_ok=True)
            if root.is_symlink() or root.is_junction():
                raise APIError(400, "workspace_root_unavailable")
            path = root / name
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise APIError(409, "workspace_name_taken") from None
        except (OSError, ValueError):
            raise APIError(400, "workspace_create_failed") from None
        return {"path": str(path)}

    value = body.get("path")
    if (set(body) != {"path"} or not isinstance(value, str) or not Path(value).is_absolute()
            or (os.name == "nt" and not re.match(r"^[a-zA-Z]:[\\/]", value))):
        raise APIError(400, "invalid_workspace_path")
    path = workspace_directory(value, boundary)
    if any(part.casefold() in {".redis", ".memory"} for part in path.parts):
        raise APIError(400, "workspace_private_directory")
    if action == "select":
        return {"path": str(path)}
    # 只列当前层的文件夹，既不读取文件，也不递归扫描工作空间。
    folders = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.casefold() not in {".redis", ".memory"} and entry.is_dir(follow_symlinks=False):
                    folders.append(entry.name)
                    if len(folders) > 500:
                        break
    except OSError:
        raise APIError(400, "workspace_read_failed") from None
    return {"path": str(path), "parent": str(path if path == boundary else path.parent), "folders": sorted(folders[:500], key=str.casefold),
            "truncated": len(folders) > 500}


@dataclass
class ActiveRun:
    # 活跃任务的内存状态；store 保存磁盘记录，job 是执行协程，cancel 是取消信号。
    store: RunStore
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    job: asyncio.Task | None = None
    status: str = "running"
    approval: dict | None = None
    # approval 是前端可见的审批内容，decision 是后台等待用户决定的 Future。
    decision: asyncio.Future | None = None
    approval_deadline: float = 0
    question: dict | None = None
    # 回答与命令审批使用独立 Future，不能交叉授权。
    answer: asyncio.Future | None = None
    question_deadline: float = 0
    # 运行启动后、请求信息写入 Redis 前，也需要识别客户端重试。
    session_id: str | None = None
    request_id: str | None = None
    request_signature: str | None = None
    text_call: int = 0
    text_sequence: int = 0
    draft: str = ""

    def receive_text(self, call, part):
        if self.text_call != call:
            self.draft = ""
            self.text_call = call
        self.text_sequence = self.store.sequence
        self.draft += part

    def visible_text(self):
        # 跨分片的密钥不能先发一半；结尾尚可能构成密钥的部分留到下一次判断。
        text = self.store.redact(self.draft)
        keep = 0
        for secret in self.store.secrets:
            for n in range(min(len(secret) - 1, len(text)), keep, -1):
                if text.endswith(secret[:n]):
                    keep = n
                    break
        return text[:len(text) - keep]


async def read_attachments(request: Request) -> tuple[dict, dict[str, bytes]]:
    # 限制整个请求流（含表单头），解析后再核对所有文件的实际大小。
    async def bounded_stream():
        remaining = INPUT_BYTES + MAX_BODY + 1024 * 1024
        async for chunk in request.stream():
            remaining -= len(chunk)
            if remaining < 0:
                raise APIError(413, "input_byte_limit")
            yield chunk

    try:
        async with asyncio.timeout(30):
            parser = MultiPartParser(request.headers, bounded_stream(), max_fields=1,
                                     max_files=INPUT_FILES, max_part_size=MAX_BODY)
            form = await parser.parse()
            try:
                payload = form.get("request")
                if not isinstance(payload, str) or len(payload.encode("utf-8")) > MAX_BODY:
                    raise APIError(400, "invalid_attachment_form")
                body = json.loads(payload)
                if not isinstance(body, dict):
                    raise APIError(400, "json_object_required")
                uploads = {}
                remaining = INPUT_BYTES
                for key, item in form.multi_items():
                    if key == "request" and isinstance(item, str):
                        continue
                    if key != "files" or not isinstance(item, UploadFile) or not item.filename:
                        raise APIError(400, "invalid_attachment_form")
                    if item.filename in uploads:
                        raise APIError(400, "duplicate_input_file")
                    data = await item.read(remaining + 1)
                    remaining -= len(data)
                    if remaining < 0:
                        raise APIError(413, "input_byte_limit")
                    uploads[item.filename] = data
                if not uploads:
                    raise APIError(400, "invalid_attachment_form")
                return body, uploads
            finally:
                await form.close()
    except TimeoutError:
        raise APIError(408, "body_timeout") from None
    except (MultiPartException, ValueError, RecursionError):
        raise APIError(400, "invalid_attachment_form") from None


class RunManager:
    """同一时刻只运行一个任务，所有状态修改都发生在服务端事件循环内。"""

    def __init__(self, config: Config, model_factory=None, secret_values: tuple[str, ...] = (),
                 *, approval_timeout: float | None = None, account: Account | None = None,
                 endpoints: tuple[str, ...] = ()):
        # model_factory 便于测试注入模型；生产默认使用真实模型适配器。
        config.validate()
        self.root = Path(config.runs_dir).resolve()
        account_id = account.identifier if account else ""
        self.profiles = Profiles(config, self.root, account_id=account_id,
                                 vault_key=account.vault_key if account else None, endpoints=endpoints)
        self.navigation = Navigation(self.root)
        self.config = self.profiles.selected_config()
        self.secrets = tuple(value for value in secret_values if value)
        self.model_factory = model_factory or self.create_model
        self.requests_in_progress = 0
        self.approval_timeout = approval_timeout if approval_timeout is not None else config.approval_timeout_seconds
        self.process_control_blocked = False
        # 一旦无法确认命令进程树退出，就阻止新任务；此内存标记只在服务重启后重置。
        self.active: ActiveRun | None = None
        self.sessions = Sessions(config, account_id=account_id)
        self.boundary = self.root.parent / "workspaces" if account_id else None
        if self.boundary:
            self.boundary.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.boundary.resolve() != self.boundary:
                raise ValueError("invalid workspace root")
        self.owner = uuid4().hex
        self.start_lock = asyncio.Lock()
        self.compacting = False
        password = os.environ.get("HARNESS_REDIS_PASSWORD", "")
        if password:
            self.secrets += (password,)
        self.memory = Memory(config, self.secrets)
        # 第二个服务即使使用不同端口，也必须在恢复清理和创建记录前退出。
        self.root_lock = RunRootLock(self.root).acquire()

    def create_model(self):
        key = self.profiles.active_key()
        if key not in self.secrets:
            self.secrets += (key,)
            self.memory = Memory(self.config, self.secrets)
        return OpenAICompatibleModel(self.config, key)

    async def configure_model(self, action, body):
        if self.profiles.vault is None:
            raise APIError(403, "login_required")
        if action == "test":
            config, key = await asyncio.to_thread(self.profiles.draft, body)
            try:
                async with asyncio.timeout(min(30, config.request_timeout_seconds)):
                    await OpenAICompatibleModel(config, key).complete(
                        [{"role": "user", "content": "Reply with OK."}], [])
            except TimeoutError:
                raise APIError(408, "model_request_timeout") from None
            except ModelError as exc:
                raise APIError(400, exc.code) from None
            return {"ok": True}
        async with self.start_lock:
            if self.running:
                raise APIError(409, "another_run_is_active")
            await asyncio.to_thread(self.profiles.change, action, body)
            self.config = self.profiles.selected_config()
            return self.profiles.public()

    async def session_context(self, identifier, body):
        if body is not None:
            if set(body) != {"revision", "model_profile"} or type(body["revision"]) is not int:
                raise APIError(400, "invalid_compaction_request")
            if self.start_lock.locked():
                raise APIError(409, "another_run_is_active")
        try:
            if body is None:
                doc, _ = await self.sessions.load(identifier)
                return SessionContext(doc, self.config, self.memory).info()
            async with self.start_lock:
                if self.running:
                    raise APIError(409, "another_run_is_active")
                if body["model_profile"] != self.profiles.active:
                    raise APIError(409, "model_profile_changed")
                self.compacting = True
                try:
                    doc, _ = await self.sessions.load(identifier)
                    if doc["revision"] != body["revision"]:
                        raise SessionError("session_summary_conflict")
                    context = SessionContext(doc, self.config, self.memory)
                    try:
                        model = self.model_factory()
                    except ValueError:
                        raise APIError(400, "model_configuration_unavailable") from None
                    return await context.compress(model, self.secrets, self.sessions, self.memory)
                finally:
                    self.compacting = False
        except ModelError as exc:
            raise APIError(400, exc.code) from None
        except TimeoutError:
            raise APIError(408, "model_request_timeout") from None

    async def delete_history(self, body, session_id=None):
        ids = body.get("ids")
        if (set(body) != {"ids"} or not isinstance(ids, list) or not ids or (not session_id and len(ids) > 100)
                or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
            raise APIError(400, "invalid_run_selection")
        async with self.start_lock:
            self.root_lock.require(self.root)
            if self.process_control_blocked or any(self.live(i) for i in ids):
                raise APIError(409, "run_delete_blocked")
            if session_id:
                rows = await asyncio.to_thread(recent_runs, self.root)
                if {row["run_id"] for row in rows if row["session_id"] == session_id} != set(ids):
                    raise APIError(409, "conversation_changed")
                if (active := self.running) and active.session_id == session_id:
                    raise APIError(409, "run_delete_blocked")
            directories = [self.folder(i) for i in ids]
            projects = set()
            # 整批检查通过后才允许删除，必须保留未清理容器的归属证据。
            try:
                for folder in directories:
                    meta = read_json(folder / "metadata.json")
                    if session_id:
                        if meta.get("session_id") != session_id or not isinstance(meta.get("workspace"), str):
                            raise APIError(409, "conversation_changed")
                        projects.add(os.path.normcase(meta["workspace"]))
                    sandbox = read_json(folder / "sandbox.json", {"containers": []})
                    if (meta.get("run_id") != folder.name or not isinstance(sandbox.get("containers"), list)
                            or any(c.get("state") != "removed" for c in sandbox["containers"])):
                        raise APIError(409, "run_delete_blocked")
                if session_id:
                    if len(projects) != 1:
                        raise APIError(409, "conversation_changed")
                    await self.sessions.remove(session_id, projects.pop())
                    if session_id in self.navigation.titles:
                        self.navigation.rename(session_id, "")
                for folder in directories:
                    await asyncio.to_thread(delete_record, self.root, folder)
            except (AttributeError, OSError, ValueError):
                raise APIError(409, "run_delete_failed") from None
        return {"deleted": ids}

    def folder(self, run_id: str) -> Path:
        # 从受校验的运行 ID 定位记录目录，拒绝符号链接及越出记录根目录的路径。
        try:
            return run_folder(self.root, run_id)
        except ValueError:
            raise APIError(400, "invalid_run_id") from None
        except FileNotFoundError:
            raise APIError(404, "run_not_found") from None

    @property
    def running(self) -> ActiveRun | None:
        record = self.active
        return record if record and record.job and not record.job.done() else None

    def live(self, run_id):
        record = self.running
        return record if record and record.store.run_id == run_id else None

    def transient_status(self, run_id):
        record = self.live(run_id)
        if record is None:
            return "interrupted"
        if record.cancel.is_set():
            return "cancelling"
        return "running" if record.status == "finalizing" else record.status

    def current(self, run_id: str) -> ActiveRun:
        # 取消、审批和回答只允许操作当前仍在执行的任务。
        record = self.live(run_id)
        if not record or record.status == "finalizing":
            raise APIError(409, "run_not_active")
        return record

    async def start(self, body: dict, uploads: dict[str, bytes] | None = None) -> dict:
        if self.compacting:
            raise APIError(409, "session_compacting")
        # 启动期间会等待 Redis，需串行完成检查和登记，避免两个请求同时占用运行名额。
        async with self.start_lock:
            return await self.start_locked(body, uploads or {})

    async def start_locked(self, body: dict, uploads: dict[str, bytes]) -> dict:
        # 校验任务、工作目录和单任务限制后，才创建运行记录并异步调度。
        self.root_lock.require(self.root)
        if self.process_control_blocked:
            raise APIError(409, "process_termination_unconfirmed_restart_required")
        if set(body) - {"task", "workspace", "mode", "input_files", "session_id", "request_id", "checks", "model_profile"}:
            raise APIError(400, "unknown_fields")
        task, workspace, mode = body.get("task"), body.get("workspace"), body.get("mode", "model")
        if not isinstance(task, str) or not task.strip() or len(task) > self.config.max_input_chars:
            raise APIError(400, "invalid_task")
        if (not isinstance(workspace, str) or not workspace.strip() or not isinstance(mode, str)
                or mode not in {"model", "approval_demo"}):
            raise APIError(400, "invalid_workspace_or_mode")
        path = workspace_directory(workspace, self.boundary)
        # 同一请求的身份只取决于提交内容，不受重试时输入文件或自动纳入的规范变化影响。
        submitted = body.get("input_files", [])
        if not isinstance(submitted, list) or any(not isinstance(name, str) for name in submitted):
            raise APIError(400, "invalid_input_files")
        # Web 只可追加文件断言，不能移除服务配置的检查或注入验收命令。
        extra = body.get("checks", [])
        if mode != "model" and "checks" in body:
            raise APIError(400, "invalid_task_checks")
        try:
            combined = combine_checks(self.config, extra)
        except ValueError:
            raise APIError(400, "invalid_task_checks") from None
        identity = {"task": task, "input_files": submitted, "checks": combined}
        if "model_profile" in body:
            if body["model_profile"] != self.profiles.active:
                raise APIError(409, "model_profile_changed")
            identity["model_profile"] = body["model_profile"]
        if uploads:
            if mode != "model":
                raise APIError(400, "invalid_input_files")
            identity["uploads"] = {name: digest(data) for name, data in uploads.items()}
        signature = digest(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        # 同一会话内重试时比较请求签名。本地输入按相对路径计入，上传附件按文件名和内容摘要计入。
        session_id, request_id = body.get("session_id"), body.get("request_id")
        if mode == "model":
            if self.boundary and not self.profiles.active:
                raise APIError(400, "model_key_required")
            if not isinstance(request_id, str) or not SESSION_ID.fullmatch(request_id):
                raise APIError(400, "invalid_request_id")
            doc, _ = await self.sessions.load(session_id)
            if doc["project"] != os.path.normcase(str(path)):
                raise APIError(409, "session_project_mismatch")
            active = self.running
            if active and active.session_id == session_id and active.request_id == request_id:
                if active.request_signature != signature:
                    raise APIError(409, "request_id_conflict")
                return {"run_id": active.store.run_id, "duplicate": True}
            if request_id in doc["requests"]:
                request = doc["requests"][request_id]
                if request["signature"] != signature:
                    raise APIError(409, "request_id_conflict")
                if not self.live(request["run_id"]):
                    self.folder(request["run_id"])
                return {"run_id": request["run_id"], "duplicate": True}
            if len(doc["groups"]) >= self.config.max_session_groups:
                raise APIError(409, "session_group_limit")
        elif session_id is not None or request_id is not None:
            raise APIError(400, "demo_has_no_session")
        if self.running:
            raise APIError(409, "another_run_is_active")
        try:
            names = input_names(path, submitted + list(uploads), uploads=uploads)
        except FileError as exc:
            if str(exc) in {"duplicate_input_file", "invalid_attachment_name", "input_byte_limit",
                            "input_file_excluded", "input_file_limit", "input_files_must_be_explicit_list"}:
                raise APIError(400, str(exc)) from None
            raise APIError(400, "invalid_input_files") from None
        except OSError:
            raise APIError(400, "invalid_input_files") from None
        if mode == "model" and not verification_scripts(combined).issubset(names):
            raise APIError(400, "verification_script_missing")
        # 先构建真实模型再创建记录；配置缺失直接报错，不静默切换到模拟模型。
        try:
            model = self.model_factory() if mode == "model" else None
        except ValueError:
            raise APIError(503, "model_configuration_unavailable") from None
        store = RunStore(self.root, self.secrets)
        record = ActiveRun(store, session_id=session_id, request_id=request_id, request_signature=signature)
        operation = (self.run_model(record, task, path, model, names, extra, uploads)
                     if mode == "model" else self.run_demo(record, task, path))
        record.job = asyncio.create_task(operation)
        self.active = record
        return {"run_id": store.run_id}

    async def run_model(self, record: ActiveRun, task: str, workspace: Path, model, names, checks, uploads):
        # 把 Web 的审批等待函数、阶段状态回调和取消事件注入 Runner。
        runner = None
        try:
            runner = Runner(self.config, model, secrets=self.secrets,
                            on_text=record.receive_text if isinstance(model, OpenAICompatibleModel) else None,
                            approve=lambda spec: self.request_approval(record, {**spec, "type": "shell"}, self.approval_timeout),
                            ask=lambda call_id, question, duration: self.request_question(record, call_id, question, duration),
                            phase=lambda value: setattr(record, "status", value))
            result = await runner.run(
                task, workspace, record.cancel, store=record.store, input_files=names, uploads=uploads,
                sessions=self.sessions, session_id=record.session_id, session_owner=self.owner,
                request_id=record.request_id,
                request_signature=record.request_signature, root_lock=self.root_lock,
                task_checks=checks)
            record.status = result["status"]
        except asyncio.CancelledError:
            record.status = "cancelled"
            raise
        except Exception:
            # 未处理的 IO/服务商异常只返回固定错误码，避免将原始异常写入界面或日志。
            record.status = "finalizing"
            session_error = None
            if not (record.store.directory / "result.json").is_file():
                try:
                    await self.sessions.update(record.session_id, record.store.run_id, status="interrupted")
                except SessionError as error:
                    session_error = error.code
            record.store.emit("web_run_error", code="run_start_or_storage_error", session_error=session_error)
        finally:
            if runner and runner.termination_unconfirmed:
                self.process_control_blocked = True

    async def request_question(self, record: ActiveRun, call_id: str, question: str, duration: float):
        # 等待用户期间保留原运行，收到回答后将其作为本次工具反馈返回。
        previous_status = record.status
        record.question = {"run_id": record.store.run_id, "question_id": uuid4().hex,
                           "tool_call_id": call_id, "question": question, "status": "pending",
                           "asked_at": utc_now(), "wait_timeout_seconds": duration,
                           "max_answer_chars": MAX_ANSWER_CHARS}
        record.question_deadline = time.monotonic() + duration
        record.answer = asyncio.get_running_loop().create_future()
        record.status = "awaiting_user"
        record.store.write_json("question.json", record.question)
        record.store.emit("user_question_requested", **record.question)
        try:
            return await asyncio.shield(record.answer)
        except asyncio.CancelledError:
            if record.question["status"] == "pending":
                state = ("expired" if not record.cancel.is_set()
                         and time.monotonic() >= record.question_deadline else "cancelled")
                record.question.update(status=state, closed_at=utc_now())
                record.store.write_json("question.json", record.question)
                record.store.emit("user_question_" + state, **record.question)
            raise
        finally:
            if not record.answer.done():
                record.answer.cancel()
            record.status = previous_status

    async def respond(self, run_id: str, question_id: str, body: dict):
        # 回答必须对应当前尚未过期的问题，序列化后的完整工具反馈也要符合输出预算。
        record = self.current(run_id)
        if (set(body) != {"answer"} or not isinstance(body["answer"], str)
                or not body["answer"].strip() or len(body["answer"]) > MAX_ANSWER_CHARS):
            raise APIError(400, "invalid_answer")
        question = record.question
        if (record.cancel.is_set() or record.status != "awaiting_user" or not question
                or question["question_id"] != question_id or question["status"] != "pending"
                or record.answer is None or record.answer.done()
                or time.monotonic() >= record.question_deadline):
            raise APIError(409, "question_not_pending")
        feedback = ToolResult(True, data={"question_id": question_id, "answer": body["answer"]})
        if len(json.dumps(feedback.wire(), ensure_ascii=False)) > self.config.max_output_chars:
            raise APIError(400, "answer_output_limit")
        # 先标记已回答并写入记录，再唤醒等待方，防止重复接收同一问题的回答。
        question.update(status="answered", answer=body["answer"], answered_at=utc_now())
        record.store.write_json("question.json", question)
        record.store.emit("user_answer_received", **question)
        record.answer.set_result(feedback)
        return {"accepted": True}

    async def request_approval(self, record: ActiveRun, spec: dict, duration: float):
        # 演练和 Shell 共用一次性审批，只有 Shell 工具能执行获批命令。
        previous_status = record.status
        record.approval = {**spec, "id": uuid4().hex, "run_id": record.store.run_id,
                           "status": "pending", "approval_timeout_seconds": duration}
        record.approval_deadline = time.monotonic() + duration
        record.decision = asyncio.get_running_loop().create_future()
        record.status = "awaiting_approval"
        record.store.emit("approval_requested", **record.approval)
        cancelled = asyncio.create_task(record.cancel.wait())
        try:
            done, _ = await asyncio.wait({record.decision, cancelled}, timeout=duration,
                                         return_when=asyncio.FIRST_COMPLETED)
            if record.cancel.is_set():
                return "cancelled"
            if record.decision in done:
                return record.decision.result()
            record.approval["status"] = "expired"
            record.store.emit("approval_expired", approval_id=record.approval["id"])
            return "expired"
        finally:
            record.status = previous_status
            record.decision.cancel()
            cancelled.cancel()
            if record.approval["status"] == "pending":
                record.approval["status"] = "cancelled"
                record.store.emit("approval_cancelled", approval_id=record.approval["id"])
            await asyncio.gather(cancelled, return_exceptions=True)

    async def run_demo(self, record: ActiveRun, task: str, workspace: Path):
        """演练批准、拒绝、过期和取消状态，不调用模型，也不执行真实命令。"""
        store = record.store
        started = time.monotonic()
        store.write_json("metadata.json", {"schema_version": 1, "run_id": store.run_id,
                         "task": task, "workspace": str(workspace), "mode": "approval_demo",
                         "started_at": utc_now(), "config": self.config.snapshot()})
        store.emit("run_started", provider="approval_demo")
        duration = min(self.approval_timeout, self.config.total_timeout_seconds)
        spec = {"type": "simulation", "label": "模拟操作：记录一次批准结果，不执行命令或文件写入",
                "workspace": str(workspace)}
        status, reason, answer = "unverified", "approval_demo_rejected", "模拟操作已拒绝。"
        try:
            decision = await self.request_approval(record, spec, duration)
            if decision == "cancelled":
                status, reason, answer = "cancelled", "user_cancelled", "模拟运行已取消。"
            elif decision == "expired":
                status, reason, answer = "budget_exceeded", "approval_timeout", "模拟审批已过期。"
            elif decision == "approve":
                reason, answer = "approval_demo_completed", "已批准：模拟操作完成，未执行真实命令。"
                store.emit("simulated_action_completed", approval_id=record.approval["id"])
        except asyncio.CancelledError:
            status, reason, answer = "cancelled", "server_shutdown", "服务关闭，模拟运行已取消。"
        finally:
            record.status = status
            result = {"schema_version": 1, "run_id": store.run_id, "status": status,
                      "reason": reason, "answer": answer, "verified": False, "state": None,
                      "finished_at": utc_now(), "elapsed_seconds": round(time.monotonic() - started, 3),
                      "run_directory": str(store.directory)}
            store.write_json("result.json", result)
            store.emit("run_finished", **result)

    async def cancel(self, run_id: str):
        # 设置协作式取消信号，由 Runner 处理当前操作及子进程清理；不是直接丢弃任务。
        record = self.current(run_id)
        if not record.cancel.is_set():
            record.cancel.set()
            record.store.emit("cancel_requested")
        return {"cancel_requested": True}

    async def decide(self, run_id: str, approval_id: str, body: dict):
        # 只接受 approve/reject，不能借审批接口修改已展示的命令或执行参数。
        record = self.current(run_id)
        if (set(body) != {"decision"} or not isinstance(body["decision"], str)
                or body["decision"] not in {"approve", "reject"}):
            raise APIError(400, "invalid_decision")
        if (record.cancel.is_set() or not record.approval or record.approval["id"] != approval_id
                or record.approval["status"] != "pending" or record.decision.done()
                or time.monotonic() >= record.approval_deadline):
            raise APIError(409, "approval_not_pending")
        # 同一事件循环内先更新状态再唤醒等待者，重复点击会因非 pending 状态被拒绝。
        record.approval["status"] = "approved" if body["decision"] == "approve" else "rejected"
        record.store.emit("approval_decided", approval_id=approval_id, decision=body["decision"])
        record.decision.set_result(body["decision"])
        return {"accepted": True}

    def events(self, folder: Path, after: int) -> dict:
        # 按事件序号增量分页，返回 cursor/has_more 供前端继续拉取，不重放任何操作。
        events = []
        has_more = False
        try:
            with (folder / "events.jsonl").open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        # 异常退出可能留下末尾半行 JSON，跳过坏行，不伪造缺失事件。
                        continue
                    if event["sequence"] <= after:
                        continue
                    if len(events) >= PAGE_SIZE:
                        has_more = True
                        break
                    wire = json.dumps(event["data"], ensure_ascii=False)
                    if len(wire) > DETAIL_LIMIT:
                        # 大段消息仅展示预览，但保留轮次、尝试次数等字段供界面显示进度。
                        progress = {key: event["data"][key]
                                    for key in ("turn", "attempt", "model_call", "final_response_only", "version",
                                                "name", "call_id", "purpose", "path", "added", "removed",
                                                "from_group_seq", "covered_group_seq", "input_chars_before",
                                                "input_chars_after", "input_tokens_before_estimate", "input_tokens_after_estimate",
                                                "threshold_tokens", "summary_chars", "usage", "code")
                                    if key in event["data"]}
                        if event["type"] == "tool_responded":
                            progress["result"] = {k: event["data"]["result"].get(k) for k in ("ok", "error")}
                        if event["type"] == "model_responded":
                            progress["message"] = {"content": event["data"]["message"].get("content")}
                        event["data"] = {**progress, "preview": wire[:DETAIL_LIMIT], "display_truncated": True}
                    events.append(event)
        except FileNotFoundError:
            pass
        return {"events": events, "cursor": events[-1]["sequence"] if events else after,
                "has_more": has_more}

    async def live_events(self, record, cursor):
        # 已落盘的操作按序号增量交付；预览只驻留内存，刷新时从当前回复重新开始。
        sent, previous = None, ""
        while record and not record.job.done():
            if cursor < record.store.sequence:
                page = await asyncio.to_thread(self.events, record.store.directory, cursor)
                if page["events"]:
                    cursor = page["cursor"]
                    yield json.dumps(page, ensure_ascii=False) + "\n"
                    continue
            stamp = (record.text_call, len(record.draft))
            if record.draft and cursor == record.text_sequence and sent != stamp:
                text = record.visible_text()
                append = sent and sent[0] == stamp[0] and text.startswith(previous)
                yield json.dumps({"call": record.text_call, "append": bool(append),
                                  "text": text[len(previous):] if append else text}, ensure_ascii=False) + "\n"
                previous, sent = text, stamp
            await asyncio.sleep(.04)

    def snapshot(self, run_id: str) -> dict:
        # 将磁盘快照与当前活跃状态组合成页面数据；有终态时优先采用终态文件。
        folder = self.folder(run_id)
        result = read_json(folder / "result.json")
        active = self.live(run_id)
        metadata = read_json(folder / "metadata.json", {})
        state = read_json(folder / "state.json", {}) or {}
        manifest = read_json(folder / "workspace_manifest.json", {"changes": [], "complete": False,
                            "errors": ["manifest_unavailable"]})
        return {"run_id": run_id, "status": result["status"] if result else self.transient_status(run_id),
                "finalizing": bool(active and active.status == "finalizing"),
                "metadata": metadata, "state": state, "rules": read_json(folder / "rules.json"),
                "result": result, "artifacts": manifest["changes"], "workspace_manifest": manifest,
                "sandbox": read_json(folder / "sandbox.json", {"containers": []}),
                "network": read_json(folder / "sources.json", {}),
                "summary": read_json(folder / "summary.json"), "context": read_json(folder / "context.json"),
                "long_term_memory": read_json(folder / "long_term_memory.json", {"entries": [], "references": []}),
                "checks": {"verified": bool(result and result.get("verified")),
                           "note": ("仅所配置检查项通过，不代表全部需求已验证。" if result and result.get("verified") else
                                    "最终产物核对失败，检查记录仅代表检查时的版本。" if result and result["reason"] in {
                                        "workspace_collection_incomplete", "verified_file_changed"} else
                                    "配置检查未全部通过；请查看检查证据。" if result and result.get("checks") else
                                    "尚未配置或尚未执行结果检查；模型自检可查看工具轨迹。")},
                "approval": active.approval if active else None,
                "question": (active.question if active else None)}

    async def dispatch(self, method: str, path: str, body=None):
        # 业务路由：运行列表/详情、启动、事件增量、取消、审批；不负责 HTTP 安全校验。
        if self.compacting and method == "POST" and path != "/api/memory/list":
            raise APIError(409, "session_compacting")
        if method == "POST" and path in {"/api/workspaces/browse", "/api/workspaces/select", "/api/workspaces/create"}:
            action = path.rsplit("/", 1)[1]
            result = await asyncio.to_thread(pick_workspace, action, body, self.boundary)
            if action != "browse":
                self.navigation.select(result["path"])
            return result
        thread = re.fullmatch(r"/api/sessions/([0-9a-f]{32})/(messages|rename|delete)", path)
        if thread and method == "GET" and thread[2] == "messages":
            return {"turns": await asyncio.to_thread(conversation_turns, self.root, thread[1])}
        if thread and method == "POST" and thread[2] == "delete":
            return await self.delete_history(body, thread[1])
        if thread and method == "POST" and thread[2] == "rename":
            title = body.get("title")
            if set(body) != {"title"} or not isinstance(title, str) or not 1 <= len(title.strip()) <= 100:
                raise APIError(400, "invalid_conversation_title")
            async with self.start_lock:
                rows = await asyncio.to_thread(recent_runs, self.root)
                if not any(row["session_id"] == thread[1] for row in rows):
                    raise APIError(404, "conversation_missing")
                self.navigation.rename(thread[1], title.strip())
            return {"title": title.strip()}
        meter = re.fullmatch(r"/api/sessions/([0-9a-f]{32})/(context|compact)", path)
        if meter and (method, meter[2]) in {("GET", "context"), ("POST", "compact")}:
            return await self.session_context(meter[1], body)
        if self.boundary and method == "POST" and path.startswith("/api/memory/"):
            workspace = body.get("workspace")
            if not isinstance(workspace, str):
                raise APIError(400, "invalid_workspace_path")
            workspace_directory(workspace, self.boundary)
        if method == "POST" and path == "/api/memory/list":
            return {"entries": self.memory.list(body)}
        if method == "POST" and path in {"/api/memory/create", "/api/memory/update", "/api/memory/delete"}:
            # 运行期间仍可查询长期记忆，但禁止修改，以免本轮依赖的条目发生变化。
            if self.running:
                raise APIError(409, "memory_run_active")
            return {"entry": self.memory.mutate(path.rsplit("/", 1)[1], body)}
        if method == "POST" and path == "/api/sessions":
            if set(body) != {"workspace"} or not isinstance(body["workspace"], str) or not body["workspace"].strip():
                raise APIError(400, "invalid_session_project")
            project = workspace_directory(body["workspace"], self.boundary)
            return self.sessions.public(await self.sessions.create(os.path.normcase(str(project))))
        session_match = re.fullmatch(r"/api/sessions/([0-9a-f]{32})", path)
        if method == "GET" and session_match:
            doc, _ = await self.sessions.load(session_match[1])
            last = doc["last_run"]
            if last and last["status"] == "running" and (last["owner"] != self.owner or not self.live(last["run_id"])):
                last["status"] = "interrupted"
            return self.sessions.public(doc)
        if method == "GET" and path == "/api/models":
            return self.profiles.public()
        if method == "POST" and path in {"/api/models/save", "/api/models/activate",
                                         "/api/models/test", "/api/models/remove"}:
            return await self.configure_model(path.rsplit("/", 1)[1], body)
        if method == "POST" and path == "/api/history/delete":
            return await self.delete_history(body)
        if method == "GET" and path == "/api/runs":
            # 目录读取可能跨越任务结束。读前仍在运行的记录不能因读后任务退出被误判为中断。
            active = self.running
            live_id = active.store.run_id if active else None
            live_status = self.transient_status(live_id) if active else None
            rows = await asyncio.to_thread(recent_runs, self.root)
            return {"workspaces": self.navigation.paths, "titles": self.navigation.titles,
                    "runs": [{**row, "status": row["status"] or (
                        live_status if row["run_id"] == live_id else self.transient_status(row["run_id"]))}
                             for row in rows]}
        if method == "POST" and path == "/api/runs":
            return await self.start(body)
        match = re.fullmatch(rf"/api/runs/({RUN_ID_PATTERN})(?:/(.*))?", path)
        if not match:
            raise APIError(404, "not_found")
        run_id, action = match.groups()
        if method == "GET" and action and action.startswith("compare/"):
            try:
                return await asyncio.to_thread(compare_runs, self.root, action.removeprefix("compare/"), run_id)
            except FileNotFoundError:
                raise APIError(404, "run_not_found") from None
            except json.JSONDecodeError:
                raise APIError(409, "invalid_run_report") from None
            except ValueError as error:
                code = str(error)
                if code not in {"invalid_run_id", "demo_not_comparable", "select_different_runs",
                                "run_not_finished", "run_id_mismatch"}:
                    raise APIError(409, "invalid_run_report") from None
                raise APIError(400, code) from None
        if method == "GET" and action and action.startswith(("artifact?", "diff?")):
            # 差异预览和下载都以运行结束时的变更清单为准。下载前还要核对文件大小和哈希。
            folder = self.folder(run_id)
            if not (folder / "result.json").is_file():
                raise APIError(409, "run_not_finished")
            try:
                query = parse_qs(action.partition("?")[2], strict_parsing=True)
            except ValueError:
                raise APIError(400, "invalid_artifact_path") from None
            if set(query) != {"path"} or len(query["path"]) != 1:
                raise APIError(400, "invalid_artifact_path")
            name = query["path"][0]
            manifest = read_json(folder / "workspace_manifest.json", {})
            entry = next((e for e in manifest.get("changes", []) if e["path"] == name), None)
            if entry and action.startswith("diff?"):
                if "before_sha256" not in entry:
                    return {"unavailable": "diff_snapshot_missing"}
                return await asyncio.to_thread(artifact_diff, folder, entry, self.secrets)
            if not entry or entry["change"] == "deleted" or entry["bytes"] > 64 * 1024 * 1024:
                raise APIError(404, "artifact_unavailable")
            try:
                path = ordinary(folder / "workspace", name)
                with path.open("rb") as stream:
                    raw = stream.read(64 * 1024 * 1024 + 1)
                if len(raw) != entry["bytes"] or digest(raw) != entry["sha256"]:
                    raise APIError(409, "artifact_changed")
            except (FileError, OSError):
                raise APIError(404, "artifact_unavailable") from None
            return Response(raw, media_type="application/octet-stream", headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(Path(name).name)})
        if method == "GET" and action is None:
            return self.snapshot(run_id)
        if method == "GET" and action and action.startswith(("events?after=", "live?after=")):
            endpoint, cursor = action.split("?after=", 1)
            if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 12:
                raise APIError(400, "invalid_cursor")
            folder = self.folder(run_id)
            if endpoint == "live":
                return StreamingResponse(self.live_events(self.live(run_id), int(cursor)),
                                         media_type="application/x-ndjson",
                                         headers={"X-Accel-Buffering": "no"})
            return await asyncio.to_thread(self.events, folder, int(cursor))
        if method == "POST" and action == "cancel":
            if body:
                raise APIError(400, "unexpected_body")
            return await self.cancel(run_id)
        if method == "POST" and action and action.startswith("approvals/"):
            return await self.decide(run_id, action.removeprefix("approvals/"), body)
        if method == "POST" and action and action.startswith("questions/"):
            return await self.respond(run_id, action.removeprefix("questions/"), body)
        raise APIError(404, "not_found")

    async def recover(self):
        try:
            await recover(self.root, root_lock=self.root_lock)
        except (TerminationUnconfirmed, OSError, ValueError, KeyError):
            self.process_control_blocked = True

    async def shutdown(self):
        # 关闭服务时先发取消信号，再等待后台任务完成，使进程树清理和结果落盘有机会结束。
        async with self.start_lock:
            try:
                record = self.running
                if record:
                    record.cancel.set()
                    pending = asyncio.gather(record.job, return_exceptions=True)
                    try:
                        await asyncio.shield(pending)
                    except asyncio.CancelledError:
                        await pending
                        raise
            finally:
                try:
                    await self.sessions.close()
                finally:
                    self.root_lock.close()


# 页面仅允许同源脚本、样式和连接，并禁止缓存、内容类型猜测及被外站嵌入。
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
}


class WebAccounts(Accounts):
    """登录身份决定运行管理器；多个浏览器登录同一账号，共用同一把运行锁。"""
    def __init__(self, config: Config):
        super().__init__(Path(config.runs_dir))
        self.config = replace(config, base_url=config.base_url.rstrip("/"))
        self.managers: dict[str, RunManager] = {}
        self.lock = asyncio.Lock()
        urls = [config.base_url, *os.environ.get("HARNESS_MODEL_ENDPOINTS", "").split(",")]
        self.endpoints = tuple(dict.fromkeys(url.strip().rstrip("/") for url in urls if url.strip()))
        for endpoint in self.endpoints:
            replace(config, base_url=endpoint).validate()
            url = urlsplit(endpoint)
            if (url.port == 0 or url.username is not None or url.password is not None or "\\" in endpoint
                    or any(c.isspace() for c in endpoint) or endpoint.endswith("/chat/completions")):
                raise ValueError("invalid model endpoint")
        self.owner = RunRootLock(self.root).acquire()

    async def retire_idle(self):
        # 登录过期后释放密钥、Redis 连接和目录锁。退出登录不取消正在运行的任务。
        async with self.lock:
            active = set()
            for sid in list(self.logins):
                if login := self.current(sid):
                    active.add(login.account.identifier)
            for uid, manager in list(self.managers.items()):
                if (uid not in active and not manager.requests_in_progress and not manager.running
                        and not manager.process_control_blocked):
                    await manager.shutdown()
                    del self.managers[uid]

    async def reap(self):
        while True:
            await asyncio.sleep(60)
            await self.retire_idle()

    async def manager(self, account: Account):
        async with self.lock:
            if account.identifier not in self.managers:
                home = self.root / account.identifier
                config = replace(self.config, runs_dir=str(home / "runs"),
                                 memory_db_path=str(home / "memory.sqlite3"))
                manager = RunManager(config, account=account, endpoints=self.endpoints,
                                     secret_values=(os.environ.get("TAVILY_API_KEY", ""),))
                self.managers[account.identifier] = manager
                await manager.recover()
            return self.managers[account.identifier]

    async def shutdown(self):
        try:
            await asyncio.gather(*(manager.shutdown() for manager in self.managers.values()))
            self.managers.clear()
            self.logins.clear()
        finally:
            self.owner.close()


def create_app(service: RunManager | WebAccounts, port: int = 8765, *, public_origin: str = "") -> FastAPI:
    # 仅显式注入模型的本地嵌入调用可使用独立 RunManager。serve 固定使用账号服务。
    accounts = service if isinstance(service, WebAccounts) else None
    if not accounts and (service.boundary or service.model_factory == service.create_model):
        raise ValueError("Web service requires account authentication")
    origin = public_origin or f"http://127.0.0.1:{port}"
    address = urlsplit(origin)
    if public_origin and (not accounts or address.scheme != "https" or not address.hostname
                          or address.username is not None or address.password is not None
                          or origin != "https://" + address.netloc):
        raise ValueError("HARNESS_WEB_ORIGIN must be an HTTPS origin without a path")
    authority = address.netloc
    cookie = "__Host-harness" if public_origin else "harness_local_" + str(port)
    local_token = secrets.token_urlsafe(32) if not accounts else None

    @asynccontextmanager
    async def lifespan(app):
        reaper = asyncio.create_task(accounts.reap()) if accounts else None
        try:
            if isinstance(service, RunManager):
                await service.recover()
            yield
        finally:
            if reaper:
                reaper.cancel()
                await asyncio.gather(reaper, return_exceptions=True)
            await service.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # 先校验 Host、来源和会话令牌，防止其他网页借本地服务启动任务或批准命令。
        try:
            if request.headers.get("host") != authority:
                raise APIError(403, "invalid_host")
            source = request.headers.get("origin")
            if source is not None and source != origin:
                raise APIError(403, "invalid_origin")
            if request.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}:
                raise APIError(403, "cross_site_request")
            path = request.url.path
            public = (request.method == "GET" and path in STATIC_FILES) or (
                accounts and request.method == "POST" and not request.url.query
                and path in {"/api/login", "/api/register"})
            if not public:
                if accounts:
                    login = accounts.current(request.cookies.get(cookie, ""))
                    if not login:
                        raise APIError(401, "login_required")
                    request.state.token = login.token
                    request.state.username = login.account.name
                else:
                    request.state.token = local_token
                    request.state.username = None
                if path != "/api/session" and not secrets.compare_digest(
                        request.headers.get("x-harness-token", ""), request.state.token):
                    raise APIError(403, "invalid_token")
                request.state.manager = await accounts.manager(login.account) if accounts else service
            if request.method not in {"GET", "POST"}:
                raise APIError(405, "method_not_allowed")
            if request.method == "POST":
                # 仅任务提交接受带附件的表单，仍须通过同源和令牌检查。
                if source != origin:
                    raise APIError(403, "origin_required")
                media = request.headers.get("content-type", "").split(";")[0].strip()
                if media == "multipart/form-data" and request.url.path == "/api/runs" and not request.url.query:
                    request.state.attachments = True
                elif media != "application/json":
                    raise APIError(415, "json_required")
            manager = getattr(request.state, "manager", None)
            if manager:
                manager.requests_in_progress += 1
            try:
                response = await call_next(request)
            finally:
                if manager:
                    manager.requests_in_progress -= 1
        except APIError as error:
            response = JSONResponse({"error": error.code}, status_code=error.status)
        except Exception:
            response = JSONResponse({"error": "server_error"}, status_code=500)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.get("/api/session")
    async def session(request: Request):
        manager = request.state.manager
        return {"token": request.state.token, "username": request.state.username,
                "default_workspace": str(manager.boundary or Path.cwd()),
                "workspace_root": str(manager.boundary or WORKSPACES), "home": str(manager.boundary or Path.home()),
                "workspaces": manager.navigation.paths,
                "drives": [] if manager.boundary else (os.listdrives() if os.name == "nt" else ["/"]),
                "process_control_blocked": manager.process_control_blocked,
                "input_bytes": INPUT_BYTES, "input_count": INPUT_FILES, "read_bytes": manager.config.max_file_bytes,
                "models": manager.profiles.public(),
                "check_ids": [item["id"] for item in manager.config.checks],
                "verification_scripts": sorted(verification_scripts(manager.config.checks)),
                "network_enabled": manager.config.network_enabled,
                "network_available": manager.config.network_enabled and bool(os.environ.get("TAVILY_API_KEY"))}

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def route(request: Request, path: str):
        # 静态资源仅映射固定路径，其他请求在读取有界 JSON 后交给业务路由。
        url = "/" + path
        if request.method == "GET" and url in STATIC_FILES:
            name, mime = STATIC_FILES[url]
            return Response((STATIC / name).read_bytes(), media_type=mime)
        if getattr(request.state, "attachments", False):
            body, uploads = await read_attachments(request)
            return await request.state.manager.start(body, uploads)
        body = None
        if request.method == "POST":
            chunks = bytearray()
            # 按流读取并同时限制大小与等待时间，不依赖客户端自报 Content-Length。
            try:
                async with asyncio.timeout(5):
                    async for chunk in request.stream():
                        chunks.extend(chunk)
                        if len(chunks) > MAX_BODY:
                            raise APIError(413, "body_too_large")
            except TimeoutError:
                raise APIError(408, "body_timeout") from None
            try:
                body = json.loads(chunks)
            except (ValueError, UnicodeError, RecursionError):
                raise APIError(400, "invalid_json") from None
            if not isinstance(body, dict):
                raise APIError(400, "json_object_required")
        if request.url.query:
            url += "?" + request.url.query
        if accounts and request.method == "POST":
            if url in {"/api/login", "/api/register"}:
                name, password = body.get("username"), body.get("password")
                if (set(body) != {"username", "password"} or not isinstance(name, str)
                        or not isinstance(password, str) or len(name) > 64 or len(password) > 256):
                    raise APIError(400, "invalid_login")
                try:
                    sid = await accounts.login(name, password, register=url == "/api/register")
                except ValueError as exc:
                    code = str(exc)
                    if code not in {"invalid_username", "invalid_password", "username_taken"}:
                        code = "invalid_login"
                    raise APIError(400, code) from None
                except BlockingIOError:
                    raise APIError(429, "login_rate_limited") from None
                if not sid:
                    raise APIError(401, "invalid_login")
                accounts.logins.pop(request.cookies.get(cookie, ""), None)
                response = JSONResponse({"ok": True})
                response.set_cookie(cookie, sid, max_age=MAX_AGE, httponly=True,
                                    secure=bool(public_origin), samesite="strict")
                return response
            if url == "/api/logout":
                accounts.logins.pop(request.cookies.get(cookie, ""), None)
                response = JSONResponse({"ok": True})
                response.delete_cookie(cookie, secure=bool(public_origin), httponly=True, samesite="strict")
                return response
        return await request.state.manager.dispatch(request.method, url, body)

    @app.exception_handler(APIError)
    async def api_error(request, error):
        # 将业务层抛出的安全错误转换为一致的 HTTP JSON 响应。
        return JSONResponse({"error": error.code}, status_code=error.status)

    @app.exception_handler(ProfileError)
    async def profile_error(request, error):
        return JSONResponse({"error": str(error)}, status_code=400)

    @app.exception_handler(SessionError)
    async def session_error(request, error):
        status = (503 if error.code.startswith("redis_") else 410 if error.code == "session_missing_or_expired"
                  else 400 if error.code == "invalid_session_id" else 409)
        return JSONResponse({"error": error.code}, status_code=status)

    @app.exception_handler(MemoryError)
    async def memory_error(request, error):
        status = (503 if error.code == "memory_unavailable" else 404 if error.code == "memory_not_found"
                  else 409 if error.code in {"memory_version_conflict", "memory_topic_conflict", "memory_audit_limit", "memory_entry_limit"} else 400)
        return JSONResponse({"error": error.code}, status_code=status)

    @app.exception_handler(RunRootError)
    async def run_root_error(request, error):
        return JSONResponse({"error": error.code}, status_code=503)

    return app


async def serve(config: Config, port: int = 8765):
    # 单体服务同时托管页面和 API，只绑定 IPv4 回环地址，禁用代理头信任和访问日志。
    import uvicorn
    manager = WebAccounts(config)
    try:
        app = create_app(manager, port, public_origin=os.environ.get("HARNESS_WEB_ORIGIN", ""))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                access_log=False, proxy_headers=False, log_level="warning"))
        site = os.environ.get("HARNESS_WEB_ORIGIN") or f"http://127.0.0.1:{port}"
        print(f"Harness Web: {site}", flush=True)
        await server.serve()
    finally:
        await manager.shutdown()
