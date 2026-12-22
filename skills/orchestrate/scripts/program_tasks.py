#!/usr/bin/env python3
"""Quest task manifest preparation, cleanup and outcome helpers."""

from __future__ import annotations

import json
from pathlib import Path

import agentapi
import integrate
import plan as planner
import supervision
import tasklib
from program_io import ProgramError, now, save

def _quest_plan_spec(program: dict, quest: dict, start_sha: str | None, task_slug: str) -> dict:
    plan_path = Path(str(quest.get("plan") or ""))
    if not plan_path.is_file():
        raise ProgramError(f"quest {quest.get('id')}: plan file missing: {plan_path}")
    raw = json.loads(plan_path.read_text())
    if not isinstance(raw, dict):
        raise ProgramError(f"quest {quest.get('id')}: plan must be a JSON object")
    spec = dict(raw)
    spec["task"] = task_slug
    target = dict(spec.get("target") or {})
    target["repo"] = program["target"]["repo"]
    target["ref"] = program["target"]["ref"]
    if start_sha:
        target["start_sha"] = start_sha
    spec["target"] = target
    spec["policy"] = program["policy"]["name"]
    spec["critic"] = program["policy"].get("critic", "required")
    spec["quest"] = {
        "id": str(quest.get("id") or ""),
        "program": program["program"],
        "spec": str(quest.get("spec") or ""),
        "objective": str(quest.get("objective") or ""),
    }
    if spec.get("budget_usd") is None and program.get("budget_usd") is not None:
        spec["budget_usd"] = program["budget_usd"]
    return spec


def _git(repo: str, *args: str, timeout: int = 60) -> tuple[int, str, str]:
    return integrate.git(repo, *args, timeout=timeout)


def resolve_target_sha(program: dict) -> str:
    target = program.get("target") or {}
    start_sha = target.get("start_sha")
    if isinstance(start_sha, str) and tasklib.SHA_RE.match(start_sha):
        return start_sha
    repo = str(target.get("repo") or "")
    if not Path(repo).is_dir():
        raise ProgramError(f"target repo missing: {repo}")
    code, out, err = _git(repo, "rev-parse", str(target.get("ref") or ""))
    if code != 0 or not tasklib.SHA_RE.match(out):
        raise ProgramError(f"cannot resolve target ref {target.get('ref')!r}: {err or out}")
    target["start_sha"] = out
    program["target"] = target
    save(program)
    return out


def _sync_approvals(program: dict, task: str) -> None:
    manifest = tasklib.load(task)
    existing = {
        (str(item.get("scope")), str(item.get("note") or ""))
        for item in manifest.get("approvals", [])
        if isinstance(item, dict)
    }
    changed = False
    for item in program.get("approvals", []):
        key = (str(item.get("scope")), str(item.get("note") or ""))
        if key not in existing:
            manifest.setdefault("approvals", []).append(dict(item))
            existing.add(key)
            changed = True
    if changed:
        tasklib.save(task, manifest)


def ensure_quest_manifest(
    program: dict, quest: dict, start_sha: str, *, resume: bool
) -> tuple[dict, str]:
    task = quest["task"]
    path = tasklib.manifest_path(task)
    if path.exists():
        if not resume:
            raise ProgramError(
                f"quest {quest['id']}: task manifest already exists ({path}); use --resume"
            )
        manifest = tasklib.load(task)
        _sync_approvals(program, task)
        actual_start = str((manifest.get("target") or {}).get("start_sha") or start_sha)
        return tasklib.load(task), actual_start
    spec = _quest_plan_spec(program, quest, start_sha, task)
    plan_data = planner.build_plan(spec, int(spec.get("max_concurrency", 4)))
    planner.write_manifest(spec, plan_data)
    _sync_approvals(program, task)
    return tasklib.load(task), start_sha


def _unit_outcome(manifest: dict) -> tuple[str, str, str | None]:
    units = manifest.get("units") or {}
    states = [unit.get("state") for unit in units.values()]
    if not states:
        return "blocked", "task has no units", None
    if all(state in ("merged", "noop") for state in states):
        final_sha = (manifest.get("target") or {}).get("final_sha")
        start_sha = (manifest.get("target") or {}).get("start_sha")
        return "done", "", final_sha or start_sha
    blocked_notes = [
        f"{uid}: {unit.get('note') or unit.get('state')}"
        for uid, unit in units.items()
        if unit.get("state") == "blocked"
    ]
    if blocked_notes:
        return "blocked", "; ".join(blocked_notes)[:300], None
    return (
        "blocked",
        "quest task has non-terminal units: "
        + ", ".join(f"{uid}={unit.get('state')}" for uid, unit in units.items())[:300],
        None,
    )


def mark_task_blocked(task: str, reason: str) -> None:
    if not tasklib.manifest_path(task).exists():
        return
    manifest = tasklib.load(task)
    changed = False
    for unit in (manifest.get("units") or {}).values():
        if unit.get("state") not in tasklib.TERMINAL_STATES:
            unit["state"] = "blocked"
            unit["note"] = (reason or "supervisor stopped the task")[:300]
            changed = True
    if changed:
        tasklib.save(task, manifest)
    tasklib.append_event(task, {"type": "supervisor_stop", "reason": reason[:300]})


def cleanup_task_sessions(task: str, reason: str, *, api=None) -> dict:
    """Interrupt every recorded task session and cancel its shell jobs."""
    if not tasklib.manifest_path(task).exists():
        return {"actions": [], "errors": [], "sessions": []}
    manifest = tasklib.load(task)
    sessions: list[str] = []
    for unit in (manifest.get("units") or {}).values():
        candidates = [unit.get("session")]
        candidates.extend(unit.get("reviewer_sessions") or [])
        candidates.extend(unit.get("critic_sessions") or [])
        candidates.extend(unit.get("pipeline_sessions") or [])
        for session in candidates:
            if isinstance(session, str) and session and session not in sessions:
                sessions.append(session)
    for call in manifest.get("calls") or []:
        session = call.get("session")
        if isinstance(session, str) and session and session not in sessions:
            sessions.append(session)
    client = api if api is not None else agentapi.AgentApi()
    actions: list[str] = []
    errors: list[str] = []
    for session in sessions:
        result = supervision.stop_session(client, session, reason)
        actions.extend(f"{session}:{item}" for item in result.get("actions") or [])
        errors.extend(f"{session}:{item}" for item in result.get("errors") or [])
    tasklib.append_event(
        task,
        {"type": "cleanup_sessions", "reason": reason[:300], "actions": actions, "errors": errors},
    )
    return {"actions": actions, "errors": errors, "sessions": sessions}


def _child_failure_detail(result: dict) -> str:
    for key in ("stderr", "stdout"):
        lines = [line.strip() for line in str(result.get(key) or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:240]
    return ""
