"""Existing Web scenarios now create real isolated Redis sessions; never fake a store."""
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
password = dotenv_values(ROOT / ".env").get("HARNESS_REDIS_PASSWORD")
if password and not os.environ.get("HARNESS_REDIS_PASSWORD"):
    os.environ["HARNESS_REDIS_PASSWORD"] = password


async def session_body(manager, workspace, **fields):
    project = os.path.normcase(str(Path(workspace).resolve()))
    session = await manager.sessions.create(project)
    return {"workspace": str(workspace), "session_id": session["session_id"], "request_id": uuid4().hex, **fields}
