#!/usr/bin/env python3
"""Ordered quest program state, handoff and supervised runner.

A program is a sequence of pre-planned quests over one target repository. Normal
execution has no LLM in the loop: every quest reuses the existing task manifest
and pipeline behind a supervisor process that owns a lease and heartbeat.
"""

from __future__ import annotations

import re
from pathlib import Path

import agentapi
import integrate
import plan as planner
import supervision
import tasklib
from program_handoff import build_handoff, write_stop_card
from program_io import (
    ProgramError,
    _atomic_write,
    append_event,
    leases_dir,
    load,
    now,
    program_dir,
    program_path,
    quest_dir,
    save,
    task_slug_for,
)
from program_runner import (
    DEFAULT_CHILD_HARD_S,
    DEFAULT_CHILD_SOFT_S,
    SKILL_DIR,
    ProgramRunner,
    _run_quest,
    _summary_tail,
)
from program_status import (
    cancel,
    format_status,
    next_brief,
    quest_short_line,
    set_quest_state,
    skip,
    status_data,
    status_summary_lines,
)
from program_tasks import (
    _child_failure_detail,
    _git,
    _quest_plan_spec,
    _sync_approvals,
    _unit_outcome,
    cleanup_task_sessions,
    ensure_quest_manifest,
    mark_task_blocked,
    resolve_target_sha,
)

PROGRAM_STATES = {"planned", "running", "done", "blocked"}
QUEST_STATES = {"planned", "active", "done", "blocked", "skipped", "cancelled"}

def init_program(
    slug: str,
    repo: str,
    ref: str,
    *,
    policy: str = "default",
    critic: str = "advisory",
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


QUEST_SPEC_SECTIONS = (
    "objective",
    "constraints",
    "non goals",
    "acceptance",
    "contracts",
    "risks",
)


def validate_quest_spec(path: str | Path) -> list[str]:
    """Validate a structured quest spec template file."""
    spec_path = Path(path).expanduser()
    if not spec_path.is_file():
        return [f"quest spec missing: {spec_path}"]
    try:
        text = spec_path.read_text()
    except OSError as error:
        return [f"cannot read quest spec: {error}"]
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            current = re.sub(r"[^a-z0-9]+", " ", match.group(1).lower()).strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    problems: list[str] = []
    for required in QUEST_SPEC_SECTIONS:
        match_key = next((key for key in sections if required in key), None)
        if match_key is None:
            problems.append(f"missing section: ## {required.title()}")
        elif not "\n".join(sections[match_key]).strip():
            problems.append(f"empty section: ## {match_key.title()}")
    return problems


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
    critic_mode = (program.get("policy") or {}).get("critic", "advisory")
    if spec_file:
        problems = validate_quest_spec(spec_file)
        if problems:
            raise ValueError("invalid quest spec: " + "; ".join(problems))
    elif critic_mode in ("required", "auto"):
        raise ValueError("quest spec is required when policy.critic is required")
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
