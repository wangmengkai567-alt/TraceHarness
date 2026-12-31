"""只读运行报告。列表不加载上下文，比较不连接模型、会话或工作目录。"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .store import RUN_ID


def run_folder(root: Path, run_id: str) -> Path:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid_run_id")
    folder = root / run_id
    if (not folder.is_dir() or folder.is_symlink() or folder.is_junction()
            or not (folder / "metadata.json").is_file() or folder.resolve().parent != root):
        raise FileNotFoundError("run_not_found")
    return folder


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


@lru_cache(maxsize=2048)
def _summary(folder: Path, metadata_stamp, result_stamp):
    # 只缓存少量列表字段。原子替换、终态生成和删除都会使旧键失效。
    meta = read_json(folder / "metadata.json")
    result = read_json(folder / "result.json", {})
    return {"run_id": folder.name, "task": meta.get("task", "")[:160],
            "session_id": meta.get("session_id"), "workspace": meta.get("workspace"),
            "elapsed_seconds": result.get("elapsed_seconds"), "model_calls": result.get("model_calls"),
            "usage": result.get("usage"), "usage_coverage": result.get("usage_coverage"),
            "status": result.get("status"), "started_at": meta.get("started_at"),
            "model": meta.get("config", {}).get("model"), "mode": meta.get("mode")}


def recent_runs(root: Path, limit=100):
    candidates = []
    for path in root.iterdir():
        if RUN_ID.fullmatch(path.name):
            try:
                candidates.append((path.stat().st_mtime_ns, path.name))
            except OSError:
                continue
    rows = []
    for _, name in sorted(candidates, reverse=True):
        try:
            folder = run_folder(root, name)
            rows.append(_summary(folder, _stamp(folder / "metadata.json"), _stamp(folder / "result.json")))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if limit is not None and len(rows) == limit:
            break
    return rows


def conversation_turns(root: Path, identifier: str):
    """从运行记录还原可见问答。Redis 的摘要及过期时间只影响模型续接。"""
    turns = []
    for row in recent_runs(root, limit=None):
        if row["session_id"] != identifier:
            continue
        folder = run_folder(root, row["run_id"])
        meta = read_json(folder / "metadata.json")
        result = read_json(folder / "result.json", {})
        turns.append({**row, "task": meta["task"], "uploaded_files": meta.get("uploaded_files", []),
                      "answer": result.get("answer"), "reason": result.get("reason"),
                      "tool_calls": result.get("tool_calls"), "files": len(result.get("artifacts", []))})
    return sorted(turns, key=lambda row: (row["started_at"] or "", row["run_id"]))


def _report(folder):
    meta = read_json(folder / "metadata.json")
    result = read_json(folder / "result.json")
    if not result:
        raise ValueError("run_not_finished")
    if meta.get("mode") == "approval_demo":
        raise ValueError("demo_not_comparable")
    if meta.get("run_id") != folder.name or result.get("run_id") != folder.name:
        raise ValueError("run_id_mismatch")
    config = meta.get("config", {})
    manifest = result.get("workspace_manifest", {})
    calls = result.get("model_calls")
    coverage = result.get("usage_coverage", {}).get("total_tokens")
    # 部分响应没有 usage 时，累计值只代表已知部分，不能计算总消耗差。
    tokens = result.get("usage", {}).get("total_tokens") if calls and coverage == calls else None
    metrics = {key: result.get(key) for key in
               ("elapsed_seconds", "turns", "model_calls", "summary_calls", "tool_calls", "verification_attempts")}
    metrics.update(total_tokens=tokens,
                   artifacts=len(manifest["changes"]) if manifest.get("complete") else None)
    header = {"run_id": folder.name, "status": result["status"], "model": config.get("model"),
              "reason": result.get("reason"), "metrics": metrics}
    conditions = {
        "task": None if meta.get("task_truncated") else meta.get("task"),
        "workspace": meta.get("workspace"), "inputs": manifest.get("inputs"),
        "checks": config.get("checks"), "model": config.get("model"),
        "provider": config.get("base_url"), "session": meta.get("session_id"),
        "history_groups": meta.get("history_groups"), "memory": result.get("long_term_memory"),
        "settings": {k: v for k, v in config.items()
                     if k not in {"model", "base_url", "checks", "runs_dir", "memory_db_path"}},
    }
    return header, conditions


def compare_runs(root: Path, baseline: str, current: str):
    if baseline == current:
        raise ValueError("select_different_runs")
    left, before = _report(run_folder(root, baseline))
    right, after = _report(run_folder(root, current))
    changes, unknown = [], []
    for key, value in before.items():
        if (value is None or after[key] is None) and key != "session":
            unknown.append(key)
        elif value != after[key]:
            changes.append(key)
    delta = {}
    for key, value in left["metrics"].items():
        other = right["metrics"][key]
        delta[key] = None if value is None or other is None else round(other - value, 3)
    return {"baseline": left, "current": right, "delta": delta,
            "changed_conditions": changes, "unknown_conditions": unknown}
