"""Explicit input lists for fixtures and access to their independent run copies."""
from pathlib import Path


def test_inputs(source):
    source = Path(source)
    return [p.name for p in source.iterdir() if p.is_file() and p.name != "AGENTS.md"
            and not p.name.startswith(".env")]


def run_copy(manager):
    return manager.active.store.directory / "workspace"
