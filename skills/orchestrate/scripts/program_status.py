#!/usr/bin/env python3
"""Program status, next-quest brief and quest skip/cancel helpers."""

from __future__ import annotations

import fcntl

from program_io import ProgramError, append_event, load, now, program_dir, save


def _acquire_program_lock(slug: str):
    path = program_dir(slug) / "program.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        handle.close()
        raise ProgramError("another program runner is running for this program")
    return handle


def _release_program_lock(handle) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def set_quest_state(slug: str, qid: str, state: str, reason: str = "") -> dict:
    if state not in ("skipped", "cancelled"):
        raise ValueError("quest state must be skipped or cancelled")
    handle = _acquire_program_lock(slug)
    try:
        program = load(slug)
        quest = next((item for item in program.get("quests", []) if item.get("id") == qid), None)
        if quest is None:
            raise ValueError(f"unknown quest: {qid}")
        if quest.get("state") == "done":
            raise ProgramError(f"quest {qid} is done; cannot mark it {state}")
        if quest.get("state") == "active":
            raise ProgramError(
                f"quest {qid} is active; stop or resume the program before marking it {state}"
            )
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
    finally:
        _release_program_lock(handle)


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
