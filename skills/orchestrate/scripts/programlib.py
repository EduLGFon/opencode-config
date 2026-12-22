#!/usr/bin/env python3
"""Ordered quest program state, handoff and supervised runner.

A program is a sequence of pre-planned quests over one target repository. Normal
execution has no LLM in the loop: every quest reuses the existing task manifest
and pipeline behind a supervisor process that owns a lease and heartbeat.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import agentapi
import integrate
import plan as planner
import supervision
import tasklib

SKILL_DIR = Path(__file__).resolve().parent
PROGRAM_STATES = {"planned", "running", "done", "blocked"}
QUEST_STATES = {"planned", "active", "done", "blocked", "skipped", "cancelled"}
DEFAULT_CHILD_SOFT_S = 900
DEFAULT_CHILD_HARD_S = 14400


class ProgramError(RuntimeError):
    """Invalid program state or stopped runner with a human-readable reason."""


# ------------------------------------------------------------------ manifest io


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


# --------------------------------------------------------------- program setup


def init_program(
    slug: str,
    repo: str,
    ref: str,
    *,
    policy: str = "default",
    critic: str = "required",
    budget_usd: float | None = None,
    start_sha: str | None = None,
) -> dict:
    if not tasklib.SLUG_RE.match(slug):
        raise ValueError(f"invalid program slug: {slug!r}")
    if not str(ref or "").strip():
        raise ValueError("target ref is required")
    if policy not in tasklib.POLICIES:
        raise ValueError(f"policy must be one of {sorted(tasklib.POLICIES)}")
    if critic not in tasklib.CRITIC_MODES:
        raise ValueError(f"critic must be one of {sorted(tasklib.CRITIC_MODES)}")
    if budget_usd is not None and budget_usd < 0:
        raise ValueError("budget must be >= 0")
    if start_sha is not None and not tasklib.SHA_RE.match(start_sha):
        raise ValueError("start_sha must be a 7-40 lowercase hex SHA")
    directory = program_dir(slug)
    if program_path(slug).exists():
        raise ValueError(f"program already exists: {program_path(slug)}")
    directory.mkdir(parents=True, exist_ok=True)
    program = {
        "version": 1,
        "program": slug,
        "created_at": now(),
        "updated_at": now(),
        "state": "planned",
        "target": {
            "repo": str(Path(repo).expanduser().resolve()),
            "ref": ref,
            "start_sha": start_sha,
            "final_sha": None,
        },
        "policy": {
            "name": policy,
            "critic": critic,
            "max_tier": 2 if policy == "tier2-only" else 1,
            "allow_free": policy != "tier2-only",
        },
        "budget_usd": budget_usd,
        "approvals": [],
        "quests": [],
    }
    save(program)
    append_event(slug, {"type": "init", "policy": policy, "critic": critic})
    return program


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


def add_quest(
    slug: str,
    qid: str,
    plan_path: str,
    *,
    spec_path: str = "",
    objective: str = "",
    depends_on: list[str] | None = None,
    task: str | None = None,
) -> dict:
    program = load(slug)
    if not tasklib.SLUG_RE.match(qid):
        raise ValueError(f"invalid quest id: {qid!r}")
    if any(quest.get("id") == qid for quest in program.get("quests", [])):
        raise ValueError(f"quest already exists: {qid}")
    deps = list(depends_on or [])
    known = {quest.get("id") for quest in program.get("quests", [])}
    for dep in deps:
        if dep == qid:
            raise ValueError(f"quest {qid} depends on itself")
        if dep not in known:
            raise ValueError(f"unknown dependency quest: {dep!r}")
    plan_file = Path(plan_path).expanduser().resolve()
    if not plan_file.is_file():
        raise FileNotFoundError(f"quest plan missing: {plan_file}")
    task_slug = task or task_slug_for(slug, qid)
    if not tasklib.SLUG_RE.match(task_slug):
        raise ValueError(f"invalid quest task slug: {task_slug!r}")
    if any(quest.get("task") == task_slug for quest in program.get("quests", [])):
        raise ValueError(f"task slug already used by another quest: {task_slug}")
    spec_file = str(Path(spec_path).expanduser().resolve()) if spec_path else ""
    quest = {
        "id": qid,
        "task": task_slug,
        "objective": objective,
        "spec": spec_file,
        "plan": str(plan_file),
        "depends_on": deps,
        "state": "planned",
        "start_sha": None,
        "final_sha": None,
        "handoff": None,
        "note": "",
        "follow_ups": [],
        "attempts": 0,
        "created_at": now(),
        "started_at": None,
        "ended_at": None,
    }
    # Validate the plan now with the program target; execution re-validates with
    # the actual start SHA.
    probe_spec = _quest_plan_spec(program, quest, program["target"].get("start_sha"), task_slug)
    planner.validate_spec(probe_spec)
    program.setdefault("quests", []).append(quest)
    save(program)
    append_event(slug, {"type": "quest_add", "quest": qid, "task": task_slug})
    return quest


def approve(slug: str, scope: str, note: str = "") -> dict:
    program = load(slug)
    approval = {"at": now(), "scope": scope, "note": note}
    program.setdefault("approvals", []).append(approval)
    save(program)
    append_event(slug, {"type": "approval", "scope": scope})
    for quest in program.get("quests", []):
        if quest.get("state") != "active":
            continue
        task = quest.get("task")
        if task and tasklib.manifest_path(task).exists():
            manifest = tasklib.load(task)
            manifest.setdefault("approvals", []).append(approval)
            tasklib.save(task, manifest)
    return approval


# --------------------------------------------------------------- status / next


def set_quest_state(slug: str, qid: str, state: str, reason: str = "") -> dict:
    if state not in ("skipped", "cancelled"):
        raise ValueError("quest state must be skipped or cancelled")
    program = load(slug)
    quest = next((item for item in program.get("quests", []) if item.get("id") == qid), None)
    if quest is None:
        raise ValueError(f"unknown quest: {qid}")
    if quest.get("state") == "done":
        raise ProgramError(f"quest {qid} is done; cannot mark it {state}")
    quest["state"] = state
    quest["note"] = (reason or "").strip()[:300]
    quest["ended_at"] = now()
    quests = program.get("quests", [])
    open_quests = [
        item for item in quests if item.get("state") not in ("done", "skipped", "cancelled")
    ]
    if not open_quests:
        program["state"] = "done"
    elif program.get("state") == "blocked" and not any(
        item.get("state") == "blocked" for item in quests
    ):
        program["state"] = "planned"
    save(program)
    append_event(slug, {"type": f"quest_{state}", "quest": qid, "reason": quest["note"]})
    return quest


def skip(slug: str, qid: str, reason: str = "") -> dict:
    return set_quest_state(slug, qid, "skipped", reason)


def cancel(slug: str, qid: str, reason: str = "") -> dict:
    return set_quest_state(slug, qid, "cancelled", reason)


def quest_short_line(program: dict, quest: dict) -> str:
    deps = ",".join(quest.get("depends_on") or [])
    extra = []
    if deps:
        extra.append(f"deps={deps}")
    if quest.get("final_sha"):
        extra.append(f"final={str(quest['final_sha'])[:12]}")
    if quest.get("note"):
        extra.append(f"note={str(quest['note'])[:80]}")
    suffix = (" " + " ".join(extra)) if extra else ""
    return (
        f"{quest.get('id')} {quest.get('state')} task={quest.get('task')}"
        f" attempts={quest.get('attempts', 0)}{suffix}"
    )


def status_data(program: dict) -> dict:
    quests = program.get("quests", [])
    done = sum(1 for quest in quests if quest.get("state") == "done")
    blocked = [quest.get("id") for quest in quests if quest.get("state") == "blocked"]
    next_quest = next(
        (quest for quest in quests if quest.get("state") in ("planned", "active", "blocked")),
        None,
    )
    return {
        "program": program.get("program"),
        "state": program.get("state"),
        "target": program.get("target"),
        "policy": program.get("policy"),
        "done": done,
        "total": len(quests),
        "blocked": blocked,
        "next": next_quest.get("id") if next_quest else None,
        "quests": quests,
    }


def status_summary_lines(program: dict) -> list[str]:
    head = (
        f"{program.get('program')}: {program.get('state')} "
        f"{sum(1 for q in program.get('quests', []) if q.get('state') == 'done')}/"
        f"{len(program.get('quests', []))} done"
    )
    lines = [head]
    lines.extend(quest_short_line(program, quest) for quest in program.get("quests", []))
    return lines


def format_status(program: dict) -> str:
    target = program.get("target") or {}
    lines = [
        f"Program: {program.get('program')}  state: {program.get('state')}",
        f"Target: {target.get('repo')}@{target.get('ref')} "
        f"start={str(target.get('start_sha') or '-')[:12]} "
        f"final={str(target.get('final_sha') or '-')[:12]}",
        f"Policy: {program.get('policy', {}).get('name')} critic={program.get('policy', {}).get('critic')}",
        "",
    ]
    for quest in program.get("quests", []):
        lines.append(quest_short_line(program, quest))
        if quest.get("spec"):
            lines.append(f"  spec: {quest.get('spec')}")
        if quest.get("plan"):
            lines.append(f"  plan: {quest.get('plan')}")
        if quest.get("handoff"):
            lines.append(f"  handoff: {quest.get('handoff')}")
    return "\n".join(lines)


def next_brief(program: dict) -> dict:
    quest = next(
        (q for q in program.get("quests", []) if q.get("state") in ("planned", "active", "blocked")),
        None,
    )
    if quest is None:
        return {"program": program.get("program"), "next": None, "state": program.get("state")}
    previous_done = [q for q in program.get("quests", []) if q.get("state") == "done"]
    last_handoff = previous_done[-1].get("handoff") if previous_done else None
    target = program.get("target") or {}
    return {
        "program": program.get("program"),
        "next": quest.get("id"),
        "task": quest.get("task"),
        "state": quest.get("state"),
        "objective": quest.get("objective") or "",
        "spec": quest.get("spec") or "",
        "plan": quest.get("plan") or "",
        "depends_on": list(quest.get("depends_on") or []),
        "start_sha": quest.get("start_sha")
        or target.get("final_sha")
        or target.get("start_sha"),
        "handoff": last_handoff,
        "program_state": program.get("state"),
        "policy": program.get("policy"),
    }


# --------------------------------------------------------------- supervised run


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


def build_handoff(program: dict, quest: dict, manifest: dict | None, state: str, reason: str = "") -> dict:
    units: list[dict] = []
    follow_ups: list[str] = []
    contracts: list[str] = []
    if isinstance(manifest, dict):
        target = manifest.get("target") or {}
        for uid in sorted((manifest.get("units") or {})):
            unit = manifest["units"][uid]
            units.append(
                {
                    "id": uid,
                    "state": unit.get("state"),
                    "model": unit.get("model"),
                    "worker_sha": unit.get("worker_sha"),
                    "reviewed_sha": unit.get("reviewed_sha"),
                    "merge_sha": unit.get("merge_sha"),
                    "follow_ups": list(unit.get("follow_ups") or [])[:20],
                }
            )
            for item in unit.get("follow_ups") or []:
                if item not in follow_ups:
                    follow_ups.append(str(item))
            for path in unit.get("contracts") or []:
                if path not in contracts:
                    contracts.append(str(path))
        start_sha = target.get("start_sha")
        final_sha = target.get("final_sha")
    else:
        start_sha = quest.get("start_sha")
        final_sha = quest.get("final_sha")
    handoff = {
        "version": 1,
        "program": program.get("program"),
        "quest": quest.get("id"),
        "task": quest.get("task"),
        "objective": quest.get("objective") or "",
        "spec": quest.get("spec") or "",
        "state": state,
        "start_sha": start_sha,
        "final_sha": final_sha,
        "units": units,
        "contracts": contracts,
        "follow_ups": follow_ups[:30],
        "blocked_reason": reason,
        "generated_at": now(),
    }
    directory = quest_dir(program["program"], quest["id"])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "handoff.json"
    _atomic_write(path, handoff)
    return handoff


def write_stop_card(
    program: dict,
    quest: dict | None,
    reason: str,
    *,
    child: dict | None = None,
    manifest: dict | None = None,
    cleanup: dict | None = None,
) -> dict:
    blocked_units = []
    if isinstance(manifest, dict):
        for uid, unit in (manifest.get("units") or {}).items():
            if unit.get("state") == "blocked":
                blocked_units.append({"unit": uid, "note": str(unit.get("note") or "")[:200]})
    card = {
        "version": 1,
        "program": program.get("program"),
        "quest": quest.get("id") if quest else None,
        "task": quest.get("task") if quest else None,
        "reason": reason[:500],
        "child": {
            "exit": child.get("exit") if child else None,
            "timed_out": bool(child.get("timed_out")) if child else False,
            "reason": child.get("reason") if child else "",
            "stdout_tail": (child.get("stdout") or "")[-2000:] if child else "",
            "stderr_tail": (child.get("stderr") or "")[-1000:] if child else "",
            "log": child.get("stdout_path") if child else None,
        },
        "blocked_units": blocked_units,
        "cleanup": cleanup or {},
        "handoff": quest.get("handoff") if quest else None,
        "next": "resolve the blocked quest or inspect the handoff before resuming",
        "created_at": now(),
    }
    path = program_dir(program["program"]) / "stop-card.json"
    _atomic_write(path, card)
    return {"path": str(path), "card": card}


def _child_failure_detail(result: dict) -> str:
    for key in ("stderr", "stdout"):
        lines = [line.strip() for line in str(result.get(key) or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:240]
    return ""


def _run_quest(
    program: dict,
    quest: dict,
    *,
    start_sha: str,
    resume: bool,
    max_concurrency: int,
    pipeline_cmd: list[str] | None,
    child_soft_s: float,
    child_hard_s: float,
    cleanup_worktrees: bool,
    api_factory,
    supervisor_touch=None,
) -> dict:
    task = quest["task"]
    manifest, actual_start = ensure_quest_manifest(
        program, quest, start_sha, resume=resume
    )
    quest["start_sha"] = quest.get("start_sha") or actual_start
    quest["state"] = "active"
    quest["attempts"] = int(quest.get("attempts") or 0) + 1
    quest["started_at"] = quest.get("started_at") or now()
    quest["ended_at"] = None
    quest["note"] = ""
    save(program)

    heartbeat = quest_dir(program["program"], quest["id"]) / "heartbeat"
    if heartbeat.exists():
        heartbeat.unlink()
    log_dir = quest_dir(program["program"], quest["id"]) / f"run-{quest['attempts']}"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if pipeline_cmd:
        cmd = [str(token).replace("{task}", task) for token in pipeline_cmd]
    else:
        cmd = [
            sys.executable,
            str(SKILL_DIR / "pipeline.py"),
            "run-task",
            "--task",
            task,
            "--max-concurrency",
            str(max_concurrency),
            "--summary",
        ]
    if resume and "--resume" not in cmd:
        cmd.append("--resume")
    if cleanup_worktrees and "--cleanup" not in cmd:
        cmd.append("--cleanup")
    child_env = os.environ.copy()
    child_env["ORCHESTRATE_ROOT"] = str(tasklib.ROOT)
    child_env["ORCHESTRATE_HEARTBEAT"] = str(heartbeat)
    lease_store = supervision.LeaseStore(leases_dir(program["program"]))
    lease_id = f"child-{quest['id']}-{quest['attempts']}-{timestamp}"
    child = supervision.SupervisedProcess(
        cmd,
        cwd=SKILL_DIR,
        env=child_env,
        log_dir=log_dir,
        heartbeat=heartbeat,
        soft_s=child_soft_s,
        hard_s=child_hard_s,
        lease_store=lease_store,
        lease_id=lease_id,
        lease_fields={"program": program["program"], "quest": quest["id"], "task": task},
    )
    child.start()
    append_event(
        program["program"],
        {"type": "quest_start", "quest": quest["id"], "task": task, "pid": child.proc.pid},
    )
    result = child.wait(on_tick=supervisor_touch)
    append_event(
        program["program"],
        {
            "type": "quest_child_exit",
            "quest": quest["id"],
            "exit": result.get("exit"),
            "timed_out": result.get("timed_out"),
            "duration_s": result.get("duration_s"),
        },
    )

    cleanup: dict = {}
    if result.get("timed_out"):
        reason = str(result.get("reason") or "supervisor stopped the quest child")
        cleanup = cleanup_task_sessions(task, reason, api=api_factory())
        mark_task_blocked(task, reason)

    manifest = tasklib.load(task) if tasklib.manifest_path(task).exists() else None
    if manifest is None:
        state, reason, final_sha = "blocked", "task manifest missing after pipeline exit", None
    elif result.get("timed_out"):
        state, reason, final_sha = "blocked", str(result.get("reason") or "child timeout"), None
    else:
        state, reason, final_sha = _unit_outcome(manifest)
        if state == "done" and result.get("exit") not in (0, None):
            detail = _child_failure_detail(result)
            suffix = f": {detail}" if detail else ""
            state, reason, final_sha = (
                "blocked",
                f"pipeline exited {result.get('exit')}{suffix}",
                None,
            )

    handoff = build_handoff(program, quest, manifest, state, reason if state != "done" else "")
    quest["handoff"] = str(quest_dir(program["program"], quest["id"]) / "handoff.json")
    quest["note"] = reason[:300] if state != "done" else ""
    quest["ended_at"] = now()
    if state == "done":
        quest["state"] = "done"
        quest["final_sha"] = final_sha
        program.setdefault("target", {})["final_sha"] = final_sha
        stop_card = program_dir(program["program"]) / "stop-card.json"
        if stop_card.exists():
            stop_card.unlink()
        save(program)
        append_event(
            program["program"],
            {"type": "quest_done", "quest": quest["id"], "final_sha": final_sha},
        )
        return {
            "program": program["program"],
            "quest": quest["id"],
            "task": task,
            "state": "done",
            "final_sha": final_sha,
            "handoff": quest["handoff"],
            "summary": _summary_tail(result),
        }

    quest["state"] = "blocked"
    quest["final_sha"] = (manifest or {}).get("target", {}).get("final_sha")
    if quest["final_sha"]:
        program.setdefault("target", {})["final_sha"] = quest["final_sha"]
        if manifest is not None:
            manifest.setdefault("target", {})["final_sha"] = quest["final_sha"]
    save(program)
    stop_card = write_stop_card(
        program,
        quest,
        reason or f"pipeline exited {result.get('exit')}",
        child=result,
        manifest=manifest,
        cleanup=cleanup,
    )
    append_event(
        program["program"],
        {"type": "quest_blocked", "quest": quest["id"], "reason": reason[:300]},
    )
    return {
        "program": program["program"],
        "quest": quest["id"],
        "task": task,
        "state": "blocked",
        "error": reason,
        "stop_card": stop_card["path"],
        "handoff": quest["handoff"],
        "summary": _summary_tail(result),
    }


def _summary_tail(result: dict) -> list[str]:
    text = (result.get("stdout") or "").strip().splitlines()
    return text[-12:]


class ProgramRunner:
    def __init__(
        self,
        slug: str,
        *,
        resume: bool = False,
        continue_independent: bool = False,
        max_concurrency: int = 4,
        pipeline_cmd: list[str] | None = None,
        child_soft_s: float | None = None,
        child_hard_s: float | None = None,
        cleanup: bool = False,
        api_factory=agentapi.AgentApi,
    ) -> None:
        self.slug = slug
        self.resume = resume
        self.continue_independent = continue_independent
        self.max_concurrency = max(1, int(max_concurrency))
        self.pipeline_cmd = pipeline_cmd
        self.cleanup = bool(cleanup)
        self.child_soft_s = float(
            child_soft_s
            if child_soft_s is not None
            else supervision.env_seconds("ORCHESTRATE_RUN_SOFT_SECONDS", DEFAULT_CHILD_SOFT_S)
        )
        self.child_hard_s = float(
            child_hard_s
            if child_hard_s is not None
            else supervision.env_seconds("ORCHESTRATE_QUEST_HARD_SECONDS", DEFAULT_CHILD_HARD_S)
        )
        self.api_factory = api_factory
        self._lock_handle = None
        self._lease_store: supervision.LeaseStore | None = None
        self._supervisor_lease = ""
        self._lease_updated_at = 0.0
        self._lease_key: tuple | None = None

    def acquire(self) -> None:
        path = program_dir(self.slug) / "program.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            handle.close()
            raise ProgramError("another program runner is running for this program")
        self._lock_handle = handle

    def release(self) -> None:
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_handle.close()
                self._lock_handle = None

    def _lease_start(self, program: dict) -> None:
        self._lease_store = supervision.LeaseStore(leases_dir(self.slug))
        self._supervisor_lease = f"supervisor-{os.getpid()}"
        self._lease_store.write(
            self._supervisor_lease,
            {
                "kind": "program-supervisor",
                "program": self.slug,
                "owner_pid": os.getpid(),
                "state": "active",
                "started_at": now(),
                "heartbeat_at": now(),
            },
        )

    def _lease_touch(self, **extra) -> None:
        if self._lease_store is None:
            return
        key = tuple(sorted(extra.items()))
        current = time.monotonic()
        if key == self._lease_key and current - self._lease_updated_at < 2.0:
            return
        self._lease_store.update(self._supervisor_lease, heartbeat_at=now(), **extra)
        self._lease_key = key
        self._lease_updated_at = current

    def _lease_end(self) -> None:
        if self._lease_store is not None:
            self._lease_store.remove(self._supervisor_lease)

    def run(self) -> dict:
        self.acquire()
        try:
            program = load(self.slug)
            self._lease_start(program)
            program["state"] = "running"
            save(program)
            start_sha = resolve_target_sha(program)
            results: list[dict] = []
            blocked_result: dict | None = None
            for quest in program.get("quests", []):
                if quest.get("state") in ("done", "skipped", "cancelled"):
                    continue
                deps = quest.get("depends_on") or []
                unmet = [
                    dep
                    for dep in deps
                    if next(
                        (q.get("state") for q in program.get("quests", []) if q.get("id") == dep),
                        None,
                    )
                    != "done"
                ]
                if unmet:
                    quest["state"] = "blocked"
                    quest["note"] = f"dependency not done: {', '.join(unmet)}"
                    save(program)
                    blocked_result = {
                        "program": self.slug,
                        "quest": quest["id"],
                        "state": "blocked",
                        "error": quest["note"],
                    }
                    results.append(blocked_result)
                    break
                if quest.get("state") == "active" and not self.resume:
                    raise ProgramError(
                        f"quest {quest['id']} is active; rerun with --resume"
                    )
                if quest.get("state") == "blocked" and not self.resume:
                    blocked_result = {
                        "program": self.slug,
                        "quest": quest["id"],
                        "state": "blocked",
                        "error": quest.get("note") or "quest is blocked",
                        "stop_card": str(program_dir(self.slug) / "stop-card.json"),
                    }
                    results.append(blocked_result)
                    break
                self._lease_touch(quest=quest["id"], task=quest.get("task"))
                quest_start = quest.get("start_sha") or start_sha
                outcome = _run_quest(
                    program,
                    quest,
                    start_sha=quest_start,
                    resume=self.resume,
                    max_concurrency=self.max_concurrency,
                    pipeline_cmd=self.pipeline_cmd,
                    child_soft_s=self.child_soft_s,
                    child_hard_s=self.child_hard_s,
                    cleanup_worktrees=self.cleanup,
                    api_factory=self.api_factory,
                    supervisor_touch=self._lease_touch,
                )
                results.append(outcome)
                if outcome.get("state") == "done":
                    start_sha = outcome.get("final_sha") or start_sha
                    continue
                blocked_result = outcome
                if not self.continue_independent:
                    break
            quests = program.get("quests", [])
            open_quests = [
                quest for quest in quests if quest.get("state") not in ("done", "skipped", "cancelled")
            ]
            program["state"] = "done" if not open_quests else "blocked"
            save(program)
            done = sum(1 for quest in quests if quest.get("state") == "done")
            result = {
                "program": self.slug,
                "ok": program["state"] == "done",
                "state": program["state"],
                "done": done,
                "total": len(quests),
                "target": (program.get("target") or {}).get("final_sha"),
                "quests": results,
            }
            if blocked_result:
                result["blocked"] = blocked_result
            append_event(
                self.slug,
                {"type": "run_end", "state": program["state"], "done": done, "total": len(quests)},
            )
            return result
        finally:
            self._lease_end()
            self.release()
