#!/usr/bin/env python3
"""Scoped interrupt and job-cancel supervision actions."""

from __future__ import annotations

import argparse
import json
import sys

import tasklib
from supervise_api import (
    api,
    check_caller,
    check_scope,
    known_sessions,
    pipeline_sessions,
)

def cmd_interrupt(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    if args.unit:
        unit = (manifest.get("units") or {}).get(args.unit)
        if unit is None:
            print(f"ERROR: unknown unit: {args.unit}", file=sys.stderr)
            return 2
        session = unit.get("session")
        if not session:
            print(f"ERROR: unit {args.unit} has no recorded session", file=sys.stderr)
            return 2
    else:
        session = args.session
    try:
        check_scope(manifest, session, args.allow_foreign)
        if not args.allow_foreign and session not in pipeline_sessions(manifest):
            check_caller(session, args.caller)
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    try:
        result = api("post", f"/api/session/{session}/interrupt")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    # Upstream #60107: interrupting a session does not cancel its background
    # shell jobs. Cascade-cancel task-owned running shells for this session so
    # a stalled worker does not keep holding worktree locks and ports.
    cancelled_jobs: list[str] = []
    try:
        jobs = api("get", "/api/experimental/job")
    except RuntimeError:
        jobs = []
    if isinstance(jobs, list):
        for job in jobs:
            if job.get("kind") != "shell" or job.get("status") != "running":
                continue
            if job.get("sessionID") != session and job.get("childSessionID") != session:
                continue
            try:
                api("post", f"/api/experimental/job/{job.get('id')}/cancel")
            except RuntimeError as error:
                print(f"WARN: cancel {job.get('id')}: {error}", file=sys.stderr)
                continue
            cancelled_jobs.append(job.get("id"))
    unit_id = known_sessions(manifest).get(session) or args.unit
    manifest = tasklib.load(args.task)
    tasklib.add_call(
        manifest,
        unit_id,
        "worker",
        None,
        0,
        "interrupted",
        session=session,
        error=args.reason,
    )
    tasklib.save(args.task, manifest)
    tasklib.append_event(
        args.task,
        {
            "type": "interrupt",
            "unit": unit_id,
            "session": session,
            "reason": args.reason,
            "cancelled_jobs": cancelled_jobs,
        },
    )
    print(json.dumps({"session": session, "result": result, "cancelled_jobs": cancelled_jobs}))
    if cancelled_jobs:
        print(f"cancelled shell jobs: {', '.join(cancelled_jobs)}", file=sys.stderr)
    return 0


def cmd_cancel_job(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    try:
        jobs = api("get", "/api/experimental/job")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if not isinstance(jobs, list):
        jobs = []
    known = known_sessions(manifest)
    target = next((job for job in jobs if job.get("id") == args.job), None)
    if target is None:
        print(f"ERROR: job {args.job} not found", file=sys.stderr)
        return 2
    owned = target.get("sessionID") in known or target.get("childSessionID") in known
    if not owned and not args.allow_foreign:
        print(
            f"ERROR: job {args.job} belongs to no session recorded in task "
            f"{args.task!r}; pass --allow-foreign to override",
            file=sys.stderr,
        )
        return 2
    if not args.allow_foreign and args.caller:
        pipeline_owned = pipeline_sessions(manifest)
        for ses in (target.get("sessionID"), target.get("childSessionID")):
            if ses and ses not in known and ses not in pipeline_owned:
                try:
                    check_caller(ses, args.caller)
                except ValueError as error:
                    print(f"ERROR: {error}", file=sys.stderr)
                    return 2
    try:
        result = api("post", f"/api/experimental/job/{args.job}/cancel")
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    tasklib.append_event(args.task, {"type": "cancel_job", "job": args.job})
    print(json.dumps({"job": args.job, "result": result}))
    return 0
