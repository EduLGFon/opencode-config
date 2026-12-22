#!/usr/bin/env python3
"""Deterministic quest handoff and bounded stop-card writers."""

from __future__ import annotations

import tasklib
from program_io import _atomic_write, now, program_dir, quest_dir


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
