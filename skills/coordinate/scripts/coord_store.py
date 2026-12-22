#!/usr/bin/env python3
"""Shared filesystem primitives for the coordinate mailbox."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator

AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
SUBDIRS = ("agents", "claims", "proposals", "cursors", "wakes")
MESSAGE_LIMIT = 32768


class CoordError(Exception):
    """User-facing coordination failure."""


def now() -> int:
    raw = os.environ.get("COORD_NOW")
    if raw:
        try:
            return int(float(raw))
        except ValueError as error:
            raise CoordError(f"invalid COORD_NOW: {raw!r}") from error
    return int(time.time())


def validate_agent(agent: str) -> str:
    if not isinstance(agent, str) or not AGENT_RE.fullmatch(agent):
        raise CoordError(
            "invalid agent id (use letters, digits, '.', '_' or '-', max 80 chars): "
            f"{agent!r}"
        )
    return agent


def validate_name(value: str | None, label: str, limit: int = 120) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        raise CoordError(f"{label} too long (max {limit} chars)")
    return text


def git_output(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_common_dir(repo: Path) -> Path | None:
    raw = git_output(repo, "rev-parse", "--git-common-dir")
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def find_root(repo: str | None = None, create: bool = True) -> Path | None:
    override = os.environ.get("COORD_DIR")
    if override:
        root = Path(override).expanduser().resolve()
    else:
        base = Path(repo).expanduser().resolve() if repo else Path.cwd().resolve()
        if not base.exists():
            raise CoordError(f"repo path does not exist: {base}")
        common = git_common_dir(base)
        if common is None:
            return None
        root = common / "coord"
        if not create and not root.is_dir():
            return None
    if create:
        root.mkdir(parents=True, exist_ok=True)
        for name in SUBDIRS:
            (root / name).mkdir(exist_ok=True)
    return root


def resolve_root(repo: str | None = None) -> Path:
    root = find_root(repo)
    if root is None:
        raise CoordError(
            "not a git repository; run inside the repo, pass --repo, or set COORD_DIR"
        )
    return root


@contextlib.contextmanager
def locked(root: Path) -> Iterator[None]:
    with open(root / ".lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as error:
        raise CoordError(f"corrupt state file {path}: {error}") from error
    if not isinstance(value, dict):
        raise CoordError(f"state file is not an object: {path}")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                value = json.loads(text)
            except json.JSONDecodeError as error:
                raise CoordError(f"corrupt log {path}:{number}: {error}") from error
            if not isinstance(value, dict):
                raise CoordError(f"log line is not an object: {path}:{number}")
            records.append(value)
    return records


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def new_id(prefix: str) -> str:
    return f"{prefix}-{now()}-{secrets.token_hex(3)}"