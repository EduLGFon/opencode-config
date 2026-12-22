#!/usr/bin/env python3
"""Program state paths, atomic IO and audit events."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import tasklib


class ProgramError(RuntimeError):
    """Invalid program state or stopped runner with a human-readable reason."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def program_dir(slug: str) -> Path:
    if not tasklib.SLUG_RE.match(slug):
        raise ValueError(f"invalid program slug: {slug!r}")
    return tasklib.ROOT / "programs" / slug


def program_path(slug: str) -> Path:
    return program_dir(slug) / "program.json"


def quest_dir(slug: str, qid: str) -> Path:
    return program_dir(slug) / "quests" / qid


def leases_dir(slug: str) -> Path:
    return program_dir(slug) / "leases"


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".program.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save(program: dict) -> None:
    program["updated_at"] = now()
    _atomic_write(program_path(program["program"]), program)


def load(slug: str) -> dict:
    path = program_path(slug)
    if not path.exists():
        raise FileNotFoundError(f"no program for {slug}: {path}")
    program = json.loads(path.read_text())
    if not isinstance(program, dict) or program.get("program") != slug:
        raise ValueError(f"invalid program manifest: {path}")
    return program


def append_event(slug: str, event: dict) -> None:
    directory = program_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"at": now(), **event}
    with (directory / "events.jsonl").open("a") as handle:
        handle.write(json.dumps(payload) + "\n")


def task_slug_for(program: str, qid: str) -> str:
    slug = f"{program}-{qid}"
    if len(slug) > 64:
        slug = slug[:64].rstrip(".-_")
    if not tasklib.SLUG_RE.match(slug):
        raise ValueError(f"cannot derive task slug from {program!r}/{qid!r}")
    return slug
