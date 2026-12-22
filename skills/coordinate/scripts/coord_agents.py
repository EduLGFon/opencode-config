#!/usr/bin/env python3
"""Presence records, path claims and conservative glob overlap checks."""

from __future__ import annotations

import fnmatch
import os
import socket
from pathlib import Path
from typing import Any

from coord_store import (
    CoordError,
    git_output,
    locked,
    new_id,
    now,
    read_json,
    validate_agent,
    validate_name,
    write_json,
)

DEFAULT_AGENT_TTL = 300
DEFAULT_CLAIM_TTL = 900
GLOB_CHARS = ("*", "?", "[")


class CoordConflict(CoordError):
    """A claim request overlaps another agent's active claim."""

    def __init__(self, conflicts: list[dict[str, Any]]) -> None:
        super().__init__(format_conflicts(conflicts))
        self.conflicts = conflicts


def format_conflicts(conflicts: list[dict[str, Any]]) -> str:
    lines = ["path claim conflicts with another active claim:"]
    for item in conflicts:
        pairs = ", ".join(
            f"{left} vs {right}" for left, right in item["overlaps"][:3]
        )
        lines.append(
            f"  claim {item['claim']} held by {item['agent']} overlaps {pairs} "
            f"(expires in {item['expires_in_s']}s)"
        )
    lines.append("coordinate with the owner or choose disjoint paths; never edit an active claim")
    return "\n".join(lines)


def normalize_path(raw: str) -> str:
    if not isinstance(raw, str):
        raise CoordError("claim path must be a string")
    text = raw.strip().replace("\\", "/")
    if not text:
        raise CoordError("claim path is empty")
    if text.startswith("/") or text.startswith("~"):
        raise CoordError(f"claim path must be repo-relative: {raw}")
    if text.endswith("/"):
        text += "**"
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise CoordError(f"claim path must not contain '..': {raw}")
    if not parts:
        raise CoordError(f"claim path is empty: {raw!r}")
    return "/".join(parts)


def has_glob(pattern: str) -> bool:
    return any(char in pattern for char in GLOB_CHARS)


def static_prefix(pattern: str) -> list[str]:
    prefix: list[str] = []
    for part in pattern.split("/"):
        if has_glob(part):
            break
        prefix.append(part)
    return prefix


def prefixes_disjoint(first: list[str], second: list[str]) -> bool:
    for left, right in zip(first, second):
        if left != right:
            return True
    return False


def patterns_overlap(first: str, second: str) -> bool:
    left = normalize_path(first)
    right = normalize_path(second)
    left_glob = has_glob(left)
    right_glob = has_glob(right)
    if not left_glob and not right_glob:
        left_parts = left.split("/")
        right_parts = right.split("/")
        shared = min(len(left_parts), len(right_parts))
        return left_parts[:shared] == right_parts[:shared]
    if prefixes_disjoint(static_prefix(left), static_prefix(right)):
        return False
    if not left_glob and fnmatch.fnmatch(left, right):
        return True
    if not right_glob and fnmatch.fnmatch(right, left):
        return True
    # Glob claims with intersecting static prefixes are conservatively conflicting.
    return True


def repo_context(repo: str | None) -> tuple[str | None, str | None]:
    base = Path(repo).expanduser().resolve() if repo else Path.cwd().resolve()
    worktree = git_output(base, "rev-parse", "--show-toplevel") or None
    branch = git_output(base, "rev-parse", "--abbrev-ref", "HEAD") or None
    return worktree, branch


def _agent_path(root: Path, agent: str) -> Path:
    return root / "agents" / f"{agent}.json"


def _load_claims(root: Path) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for path in sorted((root / "claims").glob("*.json")):
        record = read_json(path)
        if record is not None:
            claims.append(record)
    return claims


def _claim_conflicts(
    claims: list[dict[str, Any]],
    agent: str,
    paths: list[str],
    ts: int,
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for claim in claims:
        if claim.get("agent") == agent:
            continue
        expires_at = int(claim.get("expires_at", 0))
        if expires_at <= ts:
            continue
        overlaps: list[tuple[str, str]] = []
        held_paths = claim.get("paths") or []
        for pattern in paths:
            for held in held_paths:
                if isinstance(held, str) and patterns_overlap(pattern, held):
                    overlaps.append((pattern, held))
        if overlaps:
            conflicts.append(
                {
                    "claim": claim.get("id", "?"),
                    "agent": claim.get("agent", "?"),
                    "overlaps": overlaps,
                    "task": claim.get("task"),
                    "expires_in_s": expires_at - ts,
                }
            )
    return conflicts


def _renew_claims_locked(root: Path, agent: str, ts: int) -> int:
    renewed = 0
    for path in sorted((root / "claims").glob("*.json")):
        claim = read_json(path)
        if claim is None or claim.get("agent") != agent:
            continue
        if int(claim.get("expires_at", 0)) <= ts:
            continue
        claim["updated_at"] = ts
        claim["expires_at"] = ts + int(claim.get("ttl", DEFAULT_CLAIM_TTL))
        write_json(path, claim)
        renewed += 1
    return renewed


def register_agent(
    root: Path,
    agent: str,
    *,
    task: str | None = None,
    role: str | None = None,
    summary: str | None = None,
    ttl: int = DEFAULT_AGENT_TTL,
    guard: bool | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    validate_agent(agent)
    if int(ttl) < 1:
        raise CoordError("ttl must be >= 1 second")
    clean_task = validate_name(task, "task", 120)
    clean_role = validate_name(role, "role", 60)
    clean_summary = validate_name(summary, "summary", 300)
    with locked(root):
        ts = now()
        path = _agent_path(root, agent)
        record = read_json(path) or {}
        worktree, branch = repo_context(repo)
        if worktree:
            record["worktree"] = worktree
        if branch:
            record["branch"] = branch
        if clean_task is not None:
            record["task"] = clean_task
        if clean_role is not None:
            record["role"] = clean_role
        if clean_summary is not None:
            record["summary"] = clean_summary
        record["agent"] = agent
        record["host"] = socket.gethostname()
        record["pid"] = os.getpid()
        record["ttl"] = int(ttl)
        if guard is not None:
            record["guard"] = bool(guard)
        record.setdefault("guard", False)
        record.setdefault("registered_at", ts)
        record["updated_at"] = ts
        write_json(path, record)
        return record


def touch_agent(
    root: Path,
    agent: str,
    *,
    ttl: int | None = None,
    role: str | None = None,
    create: bool = False,
    repo: str | None = None,
) -> dict[str, Any]:
    """Refresh presence and active claims; optionally auto-register with guard off."""
    validate_agent(agent)
    if ttl is not None and int(ttl) < 1:
        raise CoordError("ttl must be >= 1 second")
    clean_role = validate_name(role, "role", 60)
    with locked(root):
        ts = now()
        path = _agent_path(root, agent)
        record = read_json(path)
        if record is None:
            if not create:
                raise CoordError(f"agent {agent} is not registered; run register first")
            worktree, branch = repo_context(repo)
            record = {
                "agent": agent,
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "ttl": int(ttl) if ttl is not None else DEFAULT_AGENT_TTL,
                "guard": False,
                "registered_at": ts,
            }
            if clean_role:
                record["role"] = clean_role
            if worktree:
                record["worktree"] = worktree
            if branch:
                record["branch"] = branch
        else:
            if ttl is not None:
                record["ttl"] = int(ttl)
            record["pid"] = os.getpid()
            if clean_role and not record.get("role"):
                record["role"] = clean_role
        record["updated_at"] = ts
        write_json(path, record)
        record["renewed_claims"] = _renew_claims_locked(root, agent, ts)
        return record


def heartbeat_agent(root: Path, agent: str, ttl: int | None = None) -> dict[str, Any]:
    return touch_agent(root, agent, ttl=ttl)


def leave_agent(root: Path, agent: str) -> list[str]:
    validate_agent(agent)
    with locked(root):
        released = _release_locked(root, agent)
        _agent_path(root, agent).unlink(missing_ok=True)
        return released


def list_agents(root: Path, *, include_all: bool = False) -> list[dict[str, Any]]:
    with locked(root):
        ts = now()
        agents: list[dict[str, Any]] = []
        for path in sorted((root / "agents").glob("*.json")):
            record = read_json(path)
            if record is None:
                continue
            ttl = int(record.get("ttl", DEFAULT_AGENT_TTL))
            age = max(0, ts - int(record.get("updated_at", 0)))
            live = age <= ttl
            if not live and not include_all:
                continue
            item = dict(record)
            item["live"] = live
            item["age_s"] = age
            agents.append(item)
        agents.sort(key=lambda item: (not item["live"], str(item.get("agent", ""))))
        return agents


def get_agent(root: Path, agent: str) -> dict[str, Any] | None:
    validate_agent(agent)
    with locked(root):
        record = read_json(_agent_path(root, agent))
        if record is None:
            return None
        ts = now()
        ttl = int(record.get("ttl", DEFAULT_AGENT_TTL))
        age = max(0, ts - int(record.get("updated_at", 0)))
        item = dict(record)
        item["live"] = age <= ttl
        item["age_s"] = age
        return item


def claim_paths(
    root: Path,
    agent: str,
    paths: list[str],
    *,
    task: str | None = None,
    note: str | None = None,
    ttl: int = DEFAULT_CLAIM_TTL,
) -> dict[str, Any]:
    validate_agent(agent)
    if int(ttl) < 1:
        raise CoordError("ttl must be >= 1 second")
    normalized: list[str] = []
    for raw in paths:
        pattern = normalize_path(raw)
        if pattern not in normalized:
            normalized.append(pattern)
    if not normalized:
        raise CoordError("at least one path is required")
    clean_task = validate_name(task, "task", 120)
    clean_note = validate_name(note, "note", 500)
    with locked(root):
        ts = now()
        conflicts = _claim_conflicts(_load_claims(root), agent, normalized, ts)
        if conflicts:
            raise CoordConflict(conflicts)
        record = {
            "id": new_id("c"),
            "agent": agent,
            "task": clean_task,
            "note": clean_note,
            "paths": normalized,
            "ttl": int(ttl),
            "created_at": ts,
            "updated_at": ts,
            "expires_at": ts + int(ttl),
        }
        write_json(root / "claims" / f"{record['id']}.json", record)
        return record


def _release_locked(root: Path, agent: str, claim_id: str | None = None) -> list[str]:
    released: list[str] = []
    for path in sorted((root / "claims").glob("*.json")):
        claim = read_json(path)
        if claim is None:
            continue
        if claim_id is not None:
            if claim.get("id") != claim_id:
                continue
            if claim.get("agent") != agent:
                raise CoordError(f"claim {claim_id} belongs to another agent")
        elif claim.get("agent") != agent:
            continue
        path.unlink(missing_ok=True)
        released.append(str(claim.get("id", path.stem)))
    if claim_id is not None and not released:
        raise CoordError(f"claim not found: {claim_id}")
    return released


def release_claims(root: Path, agent: str, claim_id: str | None = None) -> list[str]:
    validate_agent(agent)
    with locked(root):
        return _release_locked(root, agent, claim_id)


def list_claims(root: Path, *, include_expired: bool = False) -> list[dict[str, Any]]:
    with locked(root):
        ts = now()
        claims: list[dict[str, Any]] = []
        for claim in _load_claims(root):
            expires_at = int(claim.get("expires_at", 0))
            expired = expires_at <= ts
            if expired and not include_expired:
                continue
            item = dict(claim)
            item["expired"] = expired
            item["expires_in_s"] = expires_at - ts
            claims.append(item)
        claims.sort(key=lambda item: (item["expired"], int(item.get("expires_at", 0))))
        return claims


def guard_write(
    root: Path,
    agent: str,
    file_path: str,
    *,
    repo: str | None = None,
) -> str | None:
    """Return None when the write is allowed, else a denial message."""
    validate_agent(agent)
    record = read_json(_agent_path(root, agent))
    if record is None or not record.get("guard"):
        return None
    with locked(root):
        ts = now()
        record = read_json(_agent_path(root, agent))
        if record is None or not record.get("guard"):
            return None
        raw = Path(file_path).expanduser()
        if not raw.is_absolute():
            base = Path(repo).expanduser().resolve() if repo else Path.cwd().resolve()
            raw = base / raw
        absolute = raw.resolve()
        probe = absolute.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        top = git_output(probe, "rev-parse", "--show-toplevel")
        worktree = Path(top).resolve() if top else None
        if worktree is None and repo:
            base = Path(repo).expanduser().resolve()
            top = git_output(base, "rev-parse", "--show-toplevel")
            worktree = Path(top).resolve() if top else base
        if worktree is None:
            return "write blocked by coordinate guard: cannot resolve repository root"
        try:
            relative = absolute.relative_to(worktree).as_posix()
        except ValueError:
            return (
                "write blocked by coordinate guard: guarded agents may only write "
                f"inside the worktree ({worktree}): {absolute}"
            )
        claims = _load_claims(root)
        active_own = [
            claim
            for claim in claims
            if claim.get("agent") == agent and int(claim.get("expires_at", 0)) > ts
        ]
        own_paths = [
            pattern
            for claim in active_own
            for pattern in claim.get("paths", [])
            if isinstance(pattern, str)
        ]
        conflicts = _claim_conflicts(claims, agent, [relative], ts)
        if conflicts:
            return "write blocked: " + format_conflicts(conflicts) + f"\npath: {relative}"
        if not any(patterns_overlap(relative, pattern) for pattern in own_paths):
            held = ", ".join(own_paths) or "(none)"
            return (
                f"write blocked: guarded agent {agent} has no active claim covering {relative}. "
                f"Current claims: {held}. Claim the path first (coord_claim or coord.py claim), "
                "or leave coordination."
            )
        record["updated_at"] = ts
        write_json(_agent_path(root, agent), record)
        for claim in active_own:
            claim["updated_at"] = ts
            claim["expires_at"] = ts + int(claim.get("ttl", DEFAULT_CLAIM_TTL))
            write_json(root / "claims" / f"{claim['id']}.json", claim)
        return None