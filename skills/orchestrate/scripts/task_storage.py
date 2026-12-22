#!/usr/bin/env python3
"""Task directory paths and atomic manifest/event storage."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from task_base import SLUG_RE, now
from task_manifest import migrate_manifest


def _root() -> Path:
    import tasklib

    return tasklib.ROOT


def root_dir() -> Path:
    return _root()


def task_dir(slug: str) -> Path:
    if not SLUG_RE.match(slug):
        raise ValueError(f"invalid task slug: {slug!r}")
    return _root() / slug


def manifest_path(slug: str) -> Path:
    return task_dir(slug) / "task.json"


def reports_dir(slug: str) -> Path:
    return task_dir(slug) / "reports"


def briefs_dir(slug: str) -> Path:
    return task_dir(slug) / "briefs"


def evidence_dir(slug: str) -> Path:
    return task_dir(slug) / "evidence"


def ensure_dirs(slug: str) -> None:
    for path in (task_dir(slug), reports_dir(slug), briefs_dir(slug), evidence_dir(slug)):
        path.mkdir(parents=True, exist_ok=True)


def load(slug: str) -> dict:
    path = manifest_path(slug)
    if not path.exists():
        raise FileNotFoundError(f"no manifest for {slug}: {path}")
    return migrate_manifest(json.loads(path.read_text()))


def save(slug: str, manifest: dict) -> None:
    manifest["updated_at"] = now()
    path = manifest_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".task.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append_event(slug: str, event: dict) -> None:
    ensure_dirs(slug)
    payload = {"at": now(), **event}
    with (task_dir(slug) / "events.jsonl").open("a") as handle:
        handle.write(json.dumps(payload) + "\n")
