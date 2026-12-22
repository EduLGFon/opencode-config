#!/usr/bin/env python3
"""Single supervised quest child execution."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import supervision
import tasklib
from program_handoff import build_handoff, write_stop_card
from program_io import append_event, leases_dir, now, program_dir, quest_dir, save
from program_tasks import (
    _child_failure_detail,
    _unit_outcome,
    cleanup_task_sessions,
    ensure_quest_manifest,
    mark_task_blocked,
)

SKILL_DIR = Path(__file__).resolve().parent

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
