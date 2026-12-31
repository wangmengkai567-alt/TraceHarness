"""Existing Web scenarios now create real isolated Redis sessions; never fake a store."""
import os
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import redis.asyncio as redis
from dotenv import dotenv_values

from harness.sandbox import DOCKER

ROOT = Path(__file__).resolve().parents[1]
password = dotenv_values(ROOT / ".env").get("HARNESS_REDIS_PASSWORD")
if password and not os.environ.get("HARNESS_REDIS_PASSWORD"):
    os.environ["HARNESS_REDIS_PASSWORD"] = password


def admin_client(port):
    return redis.Redis(host="127.0.0.1", port=port, username="admin",
                       password=(ROOT / ".redis/admin-password").read_text().strip())


async def session_body(manager, workspace, **fields):
    project = os.path.normcase(str(Path(workspace).resolve()))
    session = await manager.sessions.create(project)
    return {"workspace": str(workspace), "session_id": session["session_id"], "request_id": uuid4().hex, **fields}


@contextmanager
def isolated_redis():
    """Use the project image and ACL, with a private data volume for CONFIG SET."""
    def docker(*args):
        return subprocess.check_output([DOCKER, *args], cwd=ROOT, text=True, timeout=45).strip()

    image = docker("compose", "-f", "redis/compose.yaml", "config", "--images")
    container = docker("run", "--rm", "-d", "-p", "127.0.0.1::6379",
                       "-v", f"{ROOT / 'redis/redis.conf'}:/redis.conf:ro",
                       "-v", f"{ROOT / '.redis/users.acl'}:/run/redis/users.acl:ro",
                       image, "redis-server", "/redis.conf")
    port = None
    try:
        port = int(docker("port", container, "6379/tcp").rsplit(":", 1)[1])
        yield port
    finally:
        docker("rm", "-f", container)
        if port is not None:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
