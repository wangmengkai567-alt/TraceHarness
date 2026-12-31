"""工作空间列表及自定义对话标题。问答内容仍由运行记录提供。"""
import json
import os
from pathlib import Path


class Navigation:
    def __init__(self, root: Path):
        self.path = root / ".navigation.json"
        self.paths = []
        self.titles = {}
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.paths = saved["workspaces"]
            self.titles = saved["titles"]

    def save(self, paths, titles):
        # 由持有运行目录独占锁的 Web 事件循环串行更新。
        temporary = self.path.with_suffix(".tmp")
        stream = temporary.open("x", encoding="utf-8", newline="\n")
        try:
            with stream:
                json.dump({"workspaces": paths, "titles": titles}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self.paths, self.titles = paths, titles

    def select(self, path):
        if self.paths and self.paths[0] == path:
            return
        self.save([path] + [p for p in self.paths if os.path.normcase(p) != os.path.normcase(path)], self.titles)

    def rename(self, identifier, title):
        titles = self.titles.copy()
        if title:
            titles[identifier] = title
        else:
            titles.pop(identifier, None)
        self.save(self.paths, titles)
