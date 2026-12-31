"""本机 Web 模型配置。配置文件只存连接参数，独立密钥保存在系统凭据库。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import keyring

from .config import COMPACTION_WINDOW_PERCENT, Config

FIELDS = ("model", "base_url", "model_context_window", "max_completion_tokens",
          "completion_token_parameter", "request_timeout_seconds", "auto_compact_token_limit")


class ProfileError(Exception):
    pass


def parameters(config):
    return {name: getattr(config, name) for name in FIELDS}


def credential(action, profile, *args):
    # 凭据按配置和完整服务地址隔离，修改地址后不能复用旧密钥。
    try:
        return action("Harness Studio " + profile["id"], profile["base_url"], *args)
    except Exception:
        raise ProfileError("credential_store_unavailable") from None


class Profiles:
    def __init__(self, config: Config, root: Path):
        self.startup = config
        self.path = root / ".models.json"
        self.active = "default"
        self.items = {"default": {"id": "default", "source": "env", **parameters(config)}}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for item in data["profiles"]:
                if (set(item) != {*FIELDS, "id", "source"} or item["source"] not in {"env", "vault"}
                        or not re.fullmatch("[a-f0-9]{32}", item["id"]) or item["id"] in self.items):
                    raise ProfileError("invalid_model_profile")
                self.config(item)
                self.items[item["id"]] = item
            self.active = data["active"]
            self.get(self.active)

    def get(self, identifier):
        if not isinstance(identifier, str) or identifier not in self.items:
            raise ProfileError("model_profile_changed")
        return self.items[identifier]

    def public(self):
        return {"active": self.active, "profiles": list(self.items.values()),
                "compaction_window_percent": COMPACTION_WINDOW_PERCENT,
                "env_key": bool(os.environ.get("HARNESS_API_KEY", "").strip())}

    def config(self, item):
        try:
            config = replace(self.startup, **{k: item[k] for k in FIELDS})
            config.validate()
            url = urlsplit(config.base_url)
            if (url.port == 0 or len(config.model) > 256 or len(config.base_url) > 1024
                    or any(c.isspace() or c == "\\" for c in config.base_url)
                    or config.base_url.rstrip("/").endswith("/chat/completions")):
                raise ValueError
            return config
        except (KeyError, ValueError, TypeError, OverflowError):
            raise ProfileError("invalid_model_profile") from None

    def key(self, item):
        if item["source"] == "env":
            if item["base_url"].rstrip("/") != self.startup.base_url.rstrip("/"):
                raise ProfileError("model_key_required")
            return os.environ.get("HARNESS_API_KEY", "").strip()
        return credential(keyring.get_password, item) or ""

    def draft(self, body):
        if set(body) != {*FIELDS, "id", "api_key"} or not isinstance(body["api_key"], str):
            raise ProfileError("invalid_model_profile")
        previous = self.get("default" if body["id"] == "" else body["id"])
        config = self.config(body)
        key = body["api_key"].strip()
        if not key and config.base_url.rstrip("/") == previous["base_url"].rstrip("/"):
            key = self.key(previous)
        if not key or not key.isascii() or not key.isprintable():
            raise ProfileError("model_key_required")
        if len(key) >= 8 and (key in config.base_url or key in config.model):
            raise ProfileError("invalid_model_profile")
        return config, key

    def persist(self, items, active):
        data = {"active": active, "profiles": [p for k, p in items.items() if k != "default"]}
        temporary = self.path.with_suffix(".tmp")
        created = False
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                created = True
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except OSError:
            if created:
                temporary.unlink(missing_ok=True)
            raise ProfileError("profile_write_failed") from None
        self.items, self.active = items, active

    def change(self, action, body):
        items = self.items.copy()
        if action == "save":
            config, key = self.draft(body)
            old = items.pop(body["id"]) if body["id"] not in ("", "default") else None
            if len(items) > 30:
                raise ProfileError("model_profile_limit")
            use_env = not body["api_key"].strip() and (old is None or old["source"] == "env")
            active = uuid4().hex
            item = {"id": active, "source": "env" if use_env else "vault", **parameters(config)}
            items[active] = item
            if not use_env:
                credential(keyring.set_password, item, key)
            try:
                self.persist(items, active)
            except ProfileError:
                if not use_env:
                    credential(keyring.delete_password, item)
                raise
        else:
            if set(body) != {"id"}:
                raise ProfileError("invalid_model_profile")
            item = self.get(body["id"])
            if action == "activate":
                if item["id"] != "default" and not self.key(item):
                    raise ProfileError("model_key_required")
                self.persist(items, item["id"])
                return
            if action != "remove" or item["id"] == "default":
                raise ProfileError("invalid_model_profile")
            old = items.pop(item["id"])
            self.persist(items, "default" if old["id"] == self.active else self.active)
        if old and old["source"] == "vault":
            try:
                if self.key(old):
                    credential(keyring.delete_password, old)
            except ProfileError:
                raise ProfileError("old_key_cleanup_failed") from None
