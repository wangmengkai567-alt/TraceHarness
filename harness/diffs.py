"""对比受管副本，只按清单读取并校验对应版本。"""
from difflib import SequenceMatcher

from .files import FileError, digest
from .store import redact_text
from .workspace import DIFF_BYTES, ordinary

MAX_LINES = 3000


def line_diff(before: bytes, after: bytes) -> dict:
    if max(len(before), len(after)) > DIFF_BYTES:
        return {"unavailable": "diff_size"}
    try:
        if b"\0" in before or b"\0" in after:
            return {"unavailable": "diff_binary"}
        left = before.decode("utf-8").splitlines(keepends=True)
        right = after.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return {"unavailable": "diff_binary"}
    if max(len(left), len(right)) > MAX_LINES:
        return {"unavailable": "diff_size"}
    hunks, added, removed = [], 0, 0
    for group in SequenceMatcher(None, left, right).get_grouped_opcodes(3):
        lines = []
        for kind, i, j, k, end in group:
            if kind == "equal":
                lines.extend([n+1, k+n-i+1, left[n]] for n in range(i, j))
            else:
                lines.extend([n+1, None, left[n]] for n in range(i, j))
                lines.extend([None, n+1, right[n]] for n in range(k, end))
                removed += j - i
                added += end - k
        hunks.append(lines)
    return {"added": added, "removed": removed, "hunks": hunks}


def read_version(folder, name, expected):
    if expected is None:
        return b""
    if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
        raise FileError("diff_snapshot_missing")
    path = ordinary(folder, name)
    with path.open("rb") as stream:
        data = stream.read(DIFF_BYTES + 1)
    if len(data) > DIFF_BYTES:
        raise FileError("diff_size")
    if digest(data) != expected:
        raise FileError("artifact_changed")
    return data


def artifact_diff(folder, entry, secrets):
    name = entry["path"]
    if entry.get("diff_unavailable"):
        return {"unavailable": entry["diff_unavailable"]}
    try:
        before = read_version(folder / "originals", name, entry["before_sha256"])
        after = read_version(folder / "workspace", name, entry["sha256"])
        result = line_diff(before, after)
        for hunk in result.get("hunks", []):
            for row in hunk:
                row[2] = redact_text(row[2], secrets)
        return result
    except FileError as exc:
        return {"unavailable": str(exc)}
    except OSError:
        return {"unavailable": "diff_read_error"}
