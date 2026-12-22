#!/usr/bin/env python3
"""Supervision API client, session scope and live-state probes."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import tasklib

API_TIMEOUT = 10
LOG_LINES_DEFAULT = 5000
LOG_WINDOW_MIN = 30

TS_RE = re.compile(r"timestamp=([0-9T:\-.]+Z)")

def log_path() -> Path:
    override = os.environ.get("OPENCODE_LOG")
    if override:
        return Path(override)
    return Path.home() / ".local" / "share" / "opencode" / "log" / "opencode.log"


def api(method: str, path: str, params: dict | None = None, data: object = None) -> object:
    """Call `opencode api <method> <path>` and return the `data` payload."""
    cmd = ["opencode", "api", method] + ([path] if path else [])
    for key, value in (params or {}).items():
        cmd += ["--param", f"{key}={value}"]
    if data is not None:
        cmd += ["--data", json.dumps(data)]
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=API_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"opencode api failed: {error}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(f"opencode api {method} {path} failed: {detail[-1] if detail else proc.returncode}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as error:
        raise RuntimeError(f"opencode api {method} {path} returned invalid JSON: {error}")
    if isinstance(payload, dict) and set(payload) == {"data"}:
        return payload["data"]
    return payload


def known_sessions(manifest: dict) -> dict[str, str]:
    """Map session ID to unit ID for every session the task recorded.

    Includes worker sessions, reviewer sessions and every recorded call. Pipeline
    sessions are roots, so they are task-owned without being in the caller subtree.
    """
    known: dict[str, str] = {}
    for uid, unit in (manifest.get("units") or {}).items():
        if unit.get("session"):
            known[unit["session"]] = uid
        for session in unit.get("reviewer_sessions") or []:
            known.setdefault(session, uid)
        for session in unit.get("critic_sessions") or []:
            known.setdefault(session, uid)
        for session in unit.get("pipeline_sessions") or []:
            known.setdefault(session, uid)
    for call in manifest.get("calls") or []:
        if call.get("session") and call.get("unit"):
            known.setdefault(call["session"], call["unit"])
    return known


def pipeline_sessions(manifest: dict) -> set[str]:
    """Sessions created by pipeline.py; roots are task-owned, not subtree-owned."""
    return {
        session
        for unit in (manifest.get("units") or {}).values()
        for session in (unit.get("pipeline_sessions") or [])
    }


def check_scope(manifest: dict, session: str, allow_foreign: bool) -> str | None:
    """Return the owning unit ID, or refuse a foreign session."""
    owner = known_sessions(manifest).get(session)
    if owner or allow_foreign:
        return owner
    raise ValueError(
        f"session {session} is not recorded in task {manifest.get('task')!r}; "
        "refusing to touch a session this task did not launch "
        "(pass --allow-foreign to override)"
    )


def parent_chain(session: str, depth: int = 12) -> list[str]:
    """Walk a session's ancestry via the API; returns [session, parent, ...]."""
    chain = [session]
    current = session
    for _ in range(depth):
        try:
            info = api("session.get", "", {"sessionID": current})
        except RuntimeError:
            break
        parent = info.get("parentID") if isinstance(info, dict) else None
        if not parent or parent in chain:
            break
        chain.append(parent)
        current = parent
    return chain


def check_caller(session: str, caller: str | None) -> None:
    """Refuse when the target session is outside the caller's subtree."""
    if not caller or caller == session:
        return
    chain = parent_chain(session)
    if caller not in chain:
        raise ValueError(
            f"session {session} is not in the caller's subtree (caller {caller}, "
            f"chain {' -> '.join(chain)}); pass --allow-foreign to override"
        )


def tail_lines(path: Path, limit: int) -> list[str]:
    """Read the last `limit` lines of a file without loading it whole."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            chunk = 65536
            data = b""
            while len(data.splitlines()) <= limit and size > 0:
                step = min(chunk, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
                if size == 0:
                    break
    except OSError as error:
        raise RuntimeError(f"cannot read log {path}: {error}")
    return data.decode("utf-8", "replace").splitlines()[-limit:]


def log_hits(session: str, lines: int, window_min: int) -> list[dict]:
    """Rate-limit log lines for one session inside the time window."""
    path = log_path()
    if not path.exists():
        return []
    now = datetime.now(timezone.utc)
    hits = []
    for line in tail_lines(path, lines):
        if session not in line or not tasklib.RATE_RE.search(line):
            continue
        match = TS_RE.search(line)
        at = tasklib.parse_time(match.group(1)) if match else None
        if at and (now - at).total_seconds() > window_min * 60:
            continue
        hits.append({"at": match.group(1) if match else None, "line": line[-300:]})
    return hits


def fetch_active() -> dict | None:
    """Fetch the live session map once; None on API failure."""
    try:
        active = api("get", "/api/session/active")
    except RuntimeError:
        return None
    return active if isinstance(active, dict) else {}


def job_age_min(job: dict, now: datetime) -> float | None:
    """Age of a background job in minutes, or None when unstamped."""
    started = (job.get("time") or {}).get("started")
    if not started:
        return None
    try:
        started_at = datetime.fromtimestamp(started / 1000, timezone.utc)
    except (OSError, OverflowError, TypeError, ValueError):
        return None
    return (now - started_at).total_seconds() / 60.0


def session_live(session: str, active: dict | None = None) -> dict:
    """Live state for one session: running flag, model, parent, activity.

    Pass a cached active map to avoid one API call per unit (N+1 stalls the
    plugin past its 120s cap on large tasks).
    """
    if active is None:
        active = fetch_active()
        if active is None:
            return {"session": session, "live": "unknown", "error": "active lookup failed"}
    running = isinstance(active, dict) and session in active
    try:
        info = api("session.get", "", {"sessionID": session})
    except RuntimeError as error:
        return {
            "session": session,
            "live": "running" if running else "unknown",
            "error": str(error),
        }
    if not isinstance(info, dict):
        return {"session": session, "live": "running" if running else "unknown"}
    model = info.get("model") or {}
    time = info.get("time") or {}
    return {
        "session": session,
        "live": "running" if running else "idle",
        "model": f"{model.get('providerID')}/{model.get('id')}#{model.get('variant') or 'none'}"
        if model.get("id")
        else None,
        "parent": info.get("parentID"),
        "agent": info.get("agent"),
        "title": info.get("title"),
        "busy": time.get("busy"),
        "idle": time.get("idle"),
        "outcome": info.get("outcome"),
        "cost": info.get("cost"),
    }


def message_hits(session: str, limit: int = 5) -> list[dict]:
    """Recent session messages matching the rate-limit pattern."""
    try:
        messages = api("get", f"/api/session/{session}/message")
    except RuntimeError:
        return []
    if not isinstance(messages, list):
        return []
    hits = []
    for message in messages[-limit:]:
        text = json.dumps(message)
        if tasklib.RATE_RE.search(text):
            hits.append(
                {
                    "id": message.get("id") if isinstance(message, dict) else None,
                    "excerpt": text[-300:],
                }
            )
    return hits
