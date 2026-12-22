#!/usr/bin/env python3
"""Task manifest schema creation and v1 migration."""

from __future__ import annotations

from pathlib import Path

from task_base import CRITIC_MODES, POLICIES, SCHEMA_VERSION, SLUG_RE, now

def migrate_manifest(manifest: dict) -> dict:
    """Normalize a v1 manifest to the current schema in memory.

    v1 kept reviewer verdicts under unit.reviewer_verdicts and had no critic
    policy. v2 uses one role-tagged verdicts list and an explicit policy.critic;
    missing critic policy maps to off for old tasks so resumed work is not
    retroactively blocked.
    """
    if not isinstance(manifest, dict):
        return manifest
    if manifest.get("version") == SCHEMA_VERSION:
        return manifest
    manifest["version"] = SCHEMA_VERSION
    policy = manifest.setdefault("policy", {})
    if isinstance(policy, dict) and "critic" not in policy:
        policy["critic"] = "off"
    units = manifest.get("units")
    if isinstance(units, dict):
        for unit in units.values():
            if not isinstance(unit, dict):
                continue
            verdicts = unit.get("verdicts")
            if not isinstance(verdicts, list):
                verdicts = []
            legacy = unit.pop("reviewer_verdicts", None)
            if isinstance(legacy, list):
                for entry in legacy:
                    if isinstance(entry, dict):
                        verdicts.append({"role": "reviewer", **entry})
            unit["verdicts"] = verdicts
            unit.setdefault("critic_sessions", [])
            unit.setdefault("review_rounds", 0)
            unit.setdefault("resume_calls", 0)
            unit.setdefault("model_switches", 0)
            unit.setdefault("repeat_failures", 0)
            unit.setdefault("last_failed_findings", [])
    return manifest


def new_manifest(
    task: str,
    repo: str,
    ref: str,
    policy: str = "default",
    budget_usd: float | None = None,
    start_sha: str | None = None,
    critic: str = "advisory",
    quest: dict | None = None,
) -> dict:
    if not SLUG_RE.match(task):
        raise ValueError(f"invalid task slug: {task!r}")
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {sorted(POLICIES)}")
    if critic not in CRITIC_MODES:
        raise ValueError(f"critic must be one of {sorted(CRITIC_MODES)}")
    if budget_usd is not None and budget_usd < 0:
        raise ValueError("budget must be >= 0")
    manifest = {
        "version": SCHEMA_VERSION,
        "task": task,
        "created_at": now(),
        "updated_at": now(),
        "target": {
            "repo": str(Path(repo).expanduser().resolve()),
            "ref": ref,
            "start_sha": start_sha,
        },
        "policy": {
            "name": policy,
            "max_tier": 2 if policy == "tier2-only" else 1,
            "allow_free": policy != "tier2-only",
            "critic": critic,
        },
        "budget": {"limit_usd": budget_usd, "spent_usd": 0.0},
        "approvals": [],
        "contracts": [],
        "units": {},
        "calls": [],
    }
    if isinstance(quest, dict):
        manifest["quest"] = {
            "id": str(quest.get("id") or ""),
            "program": str(quest.get("program") or ""),
            "spec": str(quest.get("spec") or ""),
            "objective": str(quest.get("objective") or ""),
        }
    return manifest


def unit_template(uid: str, objective: str, owned_paths: list[str], **fields) -> dict:
    unit = {
        "id": uid,
        "objective": objective,
        "worktree": None,
        "branch": None,
        "base_sha": None,
        "depends_on": [],
        "owned_paths": list(owned_paths),
        "contracts": [],
        "resource_isolation": "",
        "context": "",
        "acceptance": [],
        "effort": "medium",
        "risk": "normal",
        "state": "planned",
        "attempts": 0,
        "model": None,
        "implementer_family": None,
        "session": None,
        "reviewer_sessions": [],
        "critic_sessions": [],
        "pipeline_sessions": [],
        "worker_sha": None,
        "reviewed_sha": None,
        "merge_sha": None,
        "verdicts": [],
        "reports": [],
        "stall_retries": 0,
        "stalls": [],
        "review_rounds": 0,
        "resume_calls": 0,
        "model_switches": 0,
        "repeat_failures": 0,
        "last_failed_findings": [],
        "started_at": None,
        "ended_at": None,
        "note": "",
        "follow_ups": [],
    }
    unit.update(fields)
    return unit
