#!/usr/bin/env python3
"""Brief context loading and required-field checks."""

from __future__ import annotations

import json

import tasklib

STATUS_TEXT = {
    "worker": "DONE, BLOCKED or NO-OP",
    "utility": "DONE, BLOCKED or NO-OP",
    "explore": "DONE, BLOCKED or NO-OP",
    "reviewer": "PASS, FAIL, or BLOCKED (only when you cannot review independently)",
    "critic": "PASS, FAIL, or BLOCKED (only when you cannot critique independently)",
}
STATUS_SCHEMA = {
    "worker": "DONE | BLOCKED | NO-OP",
    "utility": "DONE | BLOCKED | NO-OP",
    "explore": "DONE | BLOCKED | NO-OP",
    "reviewer": "PASS | FAIL | BLOCKED",
    "critic": "PASS | FAIL | BLOCKED",
}
SHA_TEXT = {
    "worker": "HEAD SHA or null",
    "reviewer": "reviewed SHA or null",
    "critic": "reviewed SHA or null",
    "utility": "HEAD SHA or null (null when you changed nothing)",
    "explore": "null (read-only)",
}

# Fields the manifest must carry before a brief of this role can be rendered.
REQUIRED_FIELDS = {
    "worker": ("objective", "owned_paths", "worktree", "branch"),
    "reviewer": ("objective", "owned_paths", "worktree", "worker_sha"),
    "critic": ("objective", "owned_paths", "worktree", "worker_sha"),
    "explore": ("objective",),
    "utility": ("objective", "owned_paths"),
}

FORBIDDEN_WRITER = (
    "editing outside the worktree or outside owned paths",
    "changing files owned by another unit",
    "merging the integration target into the unit branch",
    "git push, deploy, migrations against shared data, history rewrite",
    "reading .env or secret files",
    "launching subagents",
    "sharing ports, databases or caches with another worktree",
)
FORBIDDEN_READONLY = (
    "editing any file",
    "merging the integration target into the unit branch",
    "git push, deploy, migrations against shared data, history rewrite",
    "reading .env or secret files",
    "launching subagents",
)


# --------------------------------------------------------------------- context


def resolve(
    task: str,
    uid: str,
    role: str,
    model: str | None = None,
    implementer_family: str | None = None,
) -> dict:
    """Load the manifest, check required fields and build the render context."""
    if role not in tasklib.ROLES:
        raise ValueError(f"role must be one of {sorted(tasklib.ROLES)}: {role!r}")
    manifest = tasklib.load(task)
    units = manifest.get("units") or {}
    if uid not in units:
        available = ", ".join(sorted(units)) or "no units"
        raise ValueError(f"unit {uid!r} not found in task {task!r} (available: {available})")
    unit = units[uid]

    missing: list[str] = []
    for field in REQUIRED_FIELDS[role]:
        value = unit.get(field)
        if value is None or value == "" or (isinstance(value, list) and not value):
            missing.append(field)
    unit_model = model or unit.get("model")
    unit_family = implementer_family or unit.get("implementer_family")
    if role in ("reviewer", "critic"):
        # Verdict roles must know the implementer to prove independence.
        if not unit_model:
            missing.append("model")
        if not unit_family:
            missing.append("implementer_family")
    if missing:
        message = (
            f"unit {uid!r} is missing fields required for a {role} brief: "
            + ", ".join(missing)
        )
        if role in ("reviewer", "critic") and ("model" in missing or "implementer_family" in missing):
            message += " (pass --model / --implementer-family)"
        raise ValueError(message)

    target = manifest.get("target") or {}
    policy_name = (manifest.get("policy") or {}).get("name") or "default"
    worktree = unit.get("worktree")
    repo = target.get("repo")
    root = worktree or repo
    base_ref = target.get("ref")
    base_sha = unit.get("base_sha")
    if base_sha:
        base = f"{base_ref} @ {base_sha}" if base_ref else str(base_sha)
    else:
        base = f"{base_ref} (base SHA not recorded; branch from the ref)" if base_ref else "unknown"
    effort = unit.get("effort") or "medium"
    quest = manifest.get("quest") if isinstance(manifest.get("quest"), dict) else {}
    reviewer_report = ""
    reviewer_findings: list[dict] = []
    for relative in reversed(unit.get("reports") or []):
        if "-reviewer-" in str(relative):
            path = tasklib.task_dir(task) / str(relative)
            reviewer_report = str(path)
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                data = None
            if isinstance(data, dict) and isinstance(data.get("findings"), list):
                reviewer_findings = [
                    dict(finding)
                    for finding in data["findings"]
                    if isinstance(finding, dict)
                ]
            break
    return {
        "task": manifest.get("task"),
        "unit": uid,
        "role": role,
        "objective": str(unit.get("objective") or "").strip(),
        "worktree": worktree,
        "repo": repo,
        "root": root,
        "base": base,
        "branch": unit.get("branch"),
        "depends_on": list(unit.get("depends_on") or []),
        "contracts": list(unit.get("contracts") or []),
        "resource_isolation": unit.get("resource_isolation") or "",
        "context": unit.get("context") or "",
        "acceptance": list(unit.get("acceptance") or []),
        "owned_paths": list(unit.get("owned_paths") or []),
        "effort": effort,
        "effort_bound": tasklib.EFFORT_MINUTES.get(effort, 30),
        "risk": unit.get("risk") or "normal",
        "reviews_needed": tasklib.required_reviews(unit),
        "policy": policy_name,
        "model": unit_model,
        "family": unit_family,
        "tier": tasklib.model_tier(unit_model),
        "worker_sha": unit.get("worker_sha"),
        "session": unit.get("session"),
        "quest_id": quest.get("id") or "",
        "quest_spec": quest.get("spec") or "",
        "quest_objective": quest.get("objective") or "",
        "reviewer_report": reviewer_report,
        "reviewer_findings": reviewer_findings,
    }
