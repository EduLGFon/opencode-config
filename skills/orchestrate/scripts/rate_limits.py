#!/usr/bin/env python3
"""Shared account-wide rate-limit cooldown ledger across tasks."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from task_base import RATE_COOLDOWN_MIN, RATE_RE, parse_time
from task_models import model_base

WINDOW_MIN = 60


def ledger_path(root: Path | str) -> Path:
    return Path(root) / "rate-limits.json"


def _now(at: datetime | None) -> datetime:
    value = at or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rate-limits.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _prune(data: dict, now: datetime) -> dict:
    cutoff = now - timedelta(minutes=WINDOW_MIN)
    kept: dict = {}
    for model, row in data.items():
        if not isinstance(row, dict):
            continue
        parsed = parse_time(row.get("last"))
        if parsed is None:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed >= cutoff:
            kept[model] = row
    return kept


def record_shared_rate_limit(
    root: Path | str,
    model: str | None,
    family: str | None,
    error: str | None,
    at: datetime | None = None,
) -> dict | None:
    """Record a quota/rate-limit/usage-limit error in the shared ledger."""
    if not model or not error or not RATE_RE.search(str(error)):
        return None
    now = _now(at)
    key = model_base(model)
    if not key:
        return None
    path = ledger_path(root)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = _prune(_read(path), now)
            row = data.get(key) if isinstance(data.get(key), dict) else {}
            row = {
                "model": key,
                "family": family or row.get("family"),
                "count": int(row.get("count") or 0) + 1,
                "last": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "error": str(error)[:300],
            }
            data[key] = row
            _write(path, data)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return row


def shared_rate_rows(
    root: Path | str,
    at: datetime | None = None,
    cooldown_min: int = RATE_COOLDOWN_MIN,
    window_min: int = WINDOW_MIN,
) -> list[dict]:
    """Shared ledger rows in the same shape as tasklib.rate_cooldowns."""
    now = _now(at)
    cutoff = now - timedelta(minutes=window_min)
    data = _read(ledger_path(root))
    rows: list[dict] = []
    for model, row in sorted(data.items()):
        if not isinstance(row, dict):
            continue
        last = parse_time(row.get("last"))
        if last is None:
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last < cutoff:
            continue
        until = last + timedelta(minutes=cooldown_min)
        rows.append(
            {
                "model": model,
                "family": row.get("family"),
                "count": int(row.get("count") or 0),
                "last": row.get("last"),
                "cooldown_until": until.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "cooling": until > now,
            }
        )
    return rows


def shared_cooling_families(root: Path | str, at: datetime | None = None) -> list[str]:
    families: list[str] = []
    for row in shared_rate_rows(root, at=at):
        if not row.get("cooling"):
            continue
        family = row.get("family")
        if family and family not in families:
            families.append(str(family))
    return families
