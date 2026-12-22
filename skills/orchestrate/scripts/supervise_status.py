#!/usr/bin/env python3
"""Read-only supervision status, rate-limit probe and orphan listing."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

import tasklib
from supervise_api import (
    api,
    check_caller,
    check_scope,
    fetch_active,
    job_age_min,
    known_sessions,
    log_hits,
    message_hits,
    pipeline_sessions,
    session_live,
)

def cmd_status(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    units = manifest.get("units") or {}
    if args.unit:
        if args.unit not in units:
            print(f"ERROR: unknown unit: {args.unit}", file=sys.stderr)
            return 2
        targets = {args.unit: units[args.unit]}
    else:
        targets = units
    try:
        jobs = api("get", "/api/experimental/job")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if not isinstance(jobs, list):
        jobs = []
    active = fetch_active()
    if active is None:
        print("ERROR: active session lookup failed", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    rows = []
    for uid, unit in sorted(targets.items()):
        session = unit.get("session")
        if not session:
            rows.append(
                {
                    "unit": uid,
                    "state": unit.get("state"),
                    "model": unit.get("model"),
                    "session": None,
                    "live": "unrecorded",
                    "jobs": [],
                }
            )
            continue
        live = session_live(session, active)
        owned = []
        for job in jobs:
            if job.get("sessionID") != session and job.get("childSessionID") != session:
                continue
            age = job_age_min(job, now)
            owned.append(
                {
                    "id": job.get("id"),
                    "kind": job.get("kind"),
                    "status": job.get("status"),
                    "age_min": round(age, 1) if age is not None else None,
                }
            )
        rows.append(
            {
                "unit": uid,
                "state": unit.get("state"),
                "model": unit.get("model"),
                "session": session,
                "live": live.get("live"),
                "live_model": live.get("model"),
                "jobs": owned,
            }
        )
    result = {"task": args.task, "rows": rows}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in rows:
            jobs_text = (
                ", ".join(
                    f"{j['kind']}:{j['id']}:{j['status']}"
                    + (f":{j['age_min']}m" if j.get("age_min") is not None else "")
                    for j in row["jobs"]
                )
                or "no jobs"
            )
            print(
                f"{row['unit']:<12} state={row['state']:<16} "
                f"session={row['session'] or '-'} live={row['live']} jobs=[{jobs_text}]"
            )
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    units = manifest.get("units") or {}
    if args.unit:
        if args.unit not in units:
            print(f"ERROR: unknown unit: {args.unit}", file=sys.stderr)
            return 2
        targets = {args.unit: units[args.unit]}
    else:
        targets = {uid: u for uid, u in units.items() if u.get("session")}
    active = fetch_active()
    if active is None:
        print("ERROR: active session lookup failed", file=sys.stderr)
        return 2
    rows = []
    limited = 0
    for uid, unit in sorted(targets.items()):
        session = unit.get("session")
        live = session_live(session, active)
        logs = log_hits(session, args.log_lines, args.log_window)
        messages = message_hits(session)
        is_limited = bool(logs or messages)
        limited += 1 if is_limited else 0
        rows.append(
            {
                "unit": uid,
                "session": session,
                "model": live.get("model") or unit.get("model"),
                "live": live.get("live"),
                "rate_limited": is_limited,
                "log_hits": len(logs),
                "message_hits": len(messages),
                "evidence": (logs + messages)[:3],
            }
        )
    if args.record:
        for row in rows:
            if not row["rate_limited"]:
                continue
            unit = units[row["unit"]]
            role = (
                "reviewer"
                if unit.get("state") in ("review_ready", "reviewing", "changes_requested")
                else "worker"
            )
            model = row["model"] or unit.get("model")
            tasklib.add_call(
                manifest,
                row["unit"],
                role,
                model,
                tasklib.model_tier(model) if model else 0,
                "error",
                session=row["session"],
                error=f"Rate limit detected live ({row['log_hits']} log, {row['message_hits']} message hits)",
            )
        tasklib.save(args.task, manifest)
        tasklib.append_event(
            args.task, {"type": "probe", "limited": limited, "recorded": True}
        )
    by_model: dict[str, dict] = {}
    for row in rows:
        key = row["model"] or "unknown"
        entry = by_model.setdefault(key, {"model": key, "sessions": 0, "limited": 0})
        entry["sessions"] += 1
        entry["limited"] += 1 if row["rate_limited"] else 0
    result = {"task": args.task, "limited": limited, "rows": rows, "by_model": sorted(by_model.values(), key=lambda e: e["model"])}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in rows:
            flag = "RATE LIMITED" if row["rate_limited"] else "ok"
            print(
                f"{row['unit']:<12} {row['model'] or '-':<40} live={row['live']:<8} {flag}"
            )
        for entry in result["by_model"]:
            if entry["limited"]:
                print(
                    f"model {entry['model']}: {entry['limited']}/{entry['sessions']} sessions limited; "
                    f"{tasklib.suggest_fallback(entry['model'], manifest.get('policy', {}).get('name', 'default'))}"
                )
    return 1 if limited else 0


def cmd_orphans(args: argparse.Namespace) -> int:
    """List running shell jobs whose owning session is no longer active.

    By default only jobs owned by sessions recorded in this task are considered.
    `--all` widens discovery to every running shell job on the server (read-only).
    `--cancel` stops each discovered orphan through the job API and records it.
    """
    manifest = tasklib.load(args.task)
    known = known_sessions(manifest)
    try:
        jobs = api("get", "/api/experimental/job")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    active = fetch_active()
    if active is None:
        print("ERROR: active session lookup failed", file=sys.stderr)
        return 2
    if not isinstance(jobs, list):
        jobs = []
    active_ids = set(active) if isinstance(active, dict) else set()
    now = datetime.now(timezone.utc)
    rows = []
    suspects = []
    for job in jobs:
        if job.get("kind") != "shell" or job.get("status") != "running":
            continue
        owner = job.get("sessionID") or (job.get("metadata") or {}).get("sessionID")
        if not owner:
            continue
        if not args.all and owner not in known:
            continue
        age = job_age_min(job, now)
        if age is not None and age < args.min_age:
            continue
        live = session_live(owner, active)
        entry = {
            "job": job.get("id"),
            "session": owner,
            "unit": known.get(owner),
            "age_min": round(age, 1) if age is not None else None,
            "session_outcome": live.get("outcome"),
            "live": live.get("live"),
            "command": (job.get("command") or job.get("title") or "")[:200],
            "owned": owner in known,
        }
        # True orphans: owner gone. Suspects: owner still active but the shell
        # has run past min_age (hung build/test in a stalled session). The old
        # code hid suspects, so a stalled worker's shell was invisible.
        if owner in active_ids:
            suspects.append(entry)
            continue
        rows.append(entry)

    cancelled: list[str] = []
    refused: list[str] = []
    cancel_targets = list(rows)
    if args.cancel and getattr(args, "cancel_suspects", False):
        cancel_targets = cancel_targets + list(suspects)
    if args.cancel:
        for row in cancel_targets:
            if not row["owned"] and not args.allow_foreign:
                refused.append(row["job"])
                continue
            try:
                api("post", f"/api/experimental/job/{row['job']}/cancel")
            except RuntimeError as error:
                print(f"ERROR: cancel {row['job']}: {error}", file=sys.stderr)
                refused.append(row["job"])
                continue
            cancelled.append(row["job"])
            tasklib.append_event(
                args.task,
                {
                    "type": "cancel_orphan",
                    "job": row["job"],
                    "unit": row["unit"],
                    "session": row["session"],
                    "reason": args.reason,
                    "suspect": row in suspects,
                },
            )

    result = {
        "task": args.task,
        "orphans": rows,
        "suspects": suspects,
        "cancelled": cancelled,
        "refused": refused,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in rows:
            print(
                f"{row['job']}  session={row['session']}  unit={row['unit'] or '-'}  "
                f"age={row['age_min'] or '-'}m  outcome={row['session_outcome'] or '-'}"
            )
            print(f"    {row['command']}")
        for row in suspects:
            print(
                f"SUSPECT {row['job']}  session={row['session']}  unit={row['unit'] or '-'}  "
                f"age={row['age_min'] or '-'}m  live={row.get('live') or '-'} (owner still active)"
            )
            print(f"    {row['command']}")
        if cancelled:
            print(f"cancelled: {', '.join(cancelled)}")
        if refused:
            print(f"refused (not owned by task): {', '.join(refused)}")
    if refused:
        return 2
    if args.cancel:
        expected = len(rows) + (len(suspects) if getattr(args, "cancel_suspects", False) else 0)
        return 0 if len(cancelled) == expected else 1
    return 1 if (rows or suspects) else 0
