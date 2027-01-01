"""Web 账号和登录会话。用户目录只使用服务端生成的账号 ID。"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.kdf.argon2 import Argon2id


MAX_AGE = 12 * 3600


@dataclass(frozen=True)
class Account:
    identifier: str
    name: str
    vault_key: bytes


@dataclass(frozen=True)
class Login:
    account: Account
    token: str
    expires: float


def derive(password: str, salt: bytes) -> tuple[bytes, bytes]:
    # 只持久化前半段用于验证。另一半用于凭据加密，不写入账号库。
    material = Argon2id(salt=salt, length=64, iterations=3, lanes=1,
                        memory_cost=65536).derive(password.encode("utf-8"))
    return material[:32], material[32:]


class Accounts:
    def __init__(self, root: Path):
        self.root = root.resolve() / ".accounts"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = self.root / "users.sqlite3"
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY COLLATE NOCASE, "
                       "id TEXT UNIQUE NOT NULL, salt BLOB NOT NULL, verifier BLOB NOT NULL)")
        self.logins: dict[str, Login] = {}
        self.attempts: deque[float] = deque()
        self.gate = asyncio.Lock()

    def create(self, name: str, password: str) -> Account:
        if not re.fullmatch("[A-Za-z0-9_.-]{1,64}", name):
            raise ValueError("invalid_username")
        if not 12 <= len(password) <= 256:
            raise ValueError("invalid_password")
        salt = os.urandom(16)
        verifier, key = derive(password, salt)
        identifier = uuid4().hex
        with closing(sqlite3.connect(self.database)) as db, db:
            try:
                db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (name, identifier, salt, verifier))
            except sqlite3.IntegrityError:
                raise ValueError("username_taken") from None
        return Account(identifier, name, key)

    def verify(self, name: str, password: str) -> Account | None:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT id, name, salt, verifier FROM users WHERE name=?", (name,)).fetchone()
        verifier, key = derive(password, row[2] if row else os.urandom(16))
        if not row or not secrets.compare_digest(verifier, row[3]):
            return None
        return Account(row[0], row[1], key)

    async def login(self, name: str, password: str, *, register: bool) -> str | None:
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - 60:
            self.attempts.popleft()
        if len(self.attempts) >= 20:
            raise BlockingIOError
        self.attempts.append(now)
        async with self.gate:
            account = await asyncio.to_thread(self.create if register else self.verify, name, password)
        if not account:
            return None
        for sid, session in list(self.logins.items()):
            if session.expires <= now:
                self.logins.pop(sid)
        sid = secrets.token_urlsafe(32)
        self.logins[sid] = Login(account, secrets.token_urlsafe(32), time.monotonic() + MAX_AGE)
        return sid

    def current(self, sid: str) -> Login | None:
        session = self.logins.get(sid)
        if session and session.expires <= time.monotonic():
            del self.logins[sid]
            return None
        return session
