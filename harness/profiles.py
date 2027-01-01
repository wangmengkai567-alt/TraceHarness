"""每个账号独立保存模型参数和加密凭据。密钥绑定账号、配置编号和服务地址。"""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import COMPACTION_WINDOW_PERCENT, Config

FIELDS = ("model", "base_url", "model_context_window", "max_completion_tokens",
          "completion_token_parameter", "request_timeout_seconds", "auto_compact_token_limit")


class ProfileError(Exception):
    pass


def parameters(config):
    return {name: getattr(config, name) for name in FIELDS}


class Profiles:
    def __init__(self, config: Config, root: Path, *, account_id: str, vault_key: bytes | None,
                 endpoints: tuple[str, ...]):
        self.startup = config
        self.path = root / ".models.json"
        self.account_id = account_id
        self.vault = AESGCM(vault_key) if vault_key is not None else None
        self.endpoints = endpoints
        self.active = ""
        self.items = {}
        if self.vault and self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for item in data["profiles"]:
                if (set(item) != {*FIELDS, "id", "encrypted_key"}
                        or not re.fullmatch("[a-f0-9]{32}", item["id"]) or item["id"] in self.items):
                    raise ProfileError("invalid_model_profile")
                self.items[item["id"]] = item
            self.active = data["active"]
            if self.active:
                self.get(self.active)

    def get(self, identifier):
        if not isinstance(identifier, str) or identifier not in self.items:
            raise ProfileError("model_profile_changed")
        return self.items[identifier]

    def selected_config(self):
        if not self.active:
            return self.startup
        return self.config(self.get(self.active))

    def public(self):
        return {"active": self.active,
                "profiles": [{k: item[k] for k in ("id", *FIELDS)} for item in self.items.values()],
                "template": {**parameters(self.startup), "id": ""},
                "endpoints": self.endpoints, "compaction_window_percent": COMPACTION_WINDOW_PERCENT}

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

    def binding(self, item):
        return json.dumps([self.account_id, item["id"], item["base_url"]]).encode()

    def key(self, item):
        if item["base_url"].rstrip("/") not in self.endpoints:
            raise ProfileError("model_endpoint_denied")
        try:
            raw = base64.b64decode(item["encrypted_key"], validate=True)
            return self.vault.decrypt(raw[:12], raw[12:], self.binding(item)).decode()
        except (InvalidTag, TypeError, ValueError):
            raise ProfileError("credential_store_unavailable") from None

    def active_key(self):
        if not self.active:
            raise ProfileError("model_key_required")
        return self.key(self.get(self.active))

    def draft(self, body):
        if set(body) != {*FIELDS, "id", "api_key"} or not isinstance(body["api_key"], str):
            raise ProfileError("invalid_model_profile")
        previous = self.get(body["id"]) if body["id"] != "" else None
        config = self.config(body)
        if config.base_url.rstrip("/") not in self.endpoints:
            raise ProfileError("model_endpoint_denied")
        key = body["api_key"].strip()
        if not key and previous and config.base_url.rstrip("/") == previous["base_url"].rstrip("/"):
            key = self.key(previous)
        if not key or len(key) > 2048 or not key.isascii() or not key.isprintable():
            raise ProfileError("model_key_required")
        if len(key) >= 8 and (key in config.base_url or key in config.model):
            raise ProfileError("invalid_model_profile")
        return config, key

    def persist(self, items, active):
        data = {"active": active, "profiles": list(items.values())}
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
            if body["id"]:
                items.pop(body["id"])
            if len(items) >= 30:
                raise ProfileError("model_profile_limit")
            active = uuid4().hex
            item = {"id": active, **parameters(config)}
            nonce = os.urandom(12)
            sealed = self.vault.encrypt(nonce, key.encode(), self.binding(item))
            item["encrypted_key"] = base64.b64encode(nonce + sealed).decode()
            items[active] = item
        else:
            if set(body) != {"id"}:
                raise ProfileError("invalid_model_profile")
            item = self.get(body["id"])
            if action == "activate":
                self.config(item)
                self.key(item)
                active = item["id"]
            elif action == "remove":
                items.pop(item["id"])
                active = "" if item["id"] == self.active else self.active
            else:
                raise ProfileError("invalid_model_profile")
        self.persist(items, active)
