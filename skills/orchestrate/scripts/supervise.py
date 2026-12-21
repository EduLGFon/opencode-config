#!/usr/bin/env python3
"""Live subagent supervision for orchestration tasks.

Wraps `opencode api` (method-path form) so the orchestrator can observe and stop
only the sessions its own task launched. Read-only except for `interrupt`,
`cancel-job` and `orphans --cancel`, which are scoped to sessions recorded in the
task manifest.

Examples:
    supervise.py status --task demo
    supervise.py status --task demo --json --unit u1
    supervise.py probe --task demo --record
    supervise.py orphans --task demo
    supervise.py orphans --task demo --all --cancel --reason "stale test run"
    supervise.py interrupt --task demo --unit u1 --reason "rate limited, retrying"
    supervise.py cancel-job --task demo --job sh_abc123

`OPENCODE_LOG` overrides the server log path (tests and custom locations).
`ORCHESTRATE_ROOT` overrides the task root, as with the other scripts.

Exit codes: 0 clean (probe: no limits, orphans: none or all cancelled),
1 attention (probe found limits, orphans found or partially cancelled),
2 usage error, API failure or scope refusal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import tasklib

API_TIMEOUT = 10
LOG_LINES_DEFAULT = 5000
LOG_WINDOW_MIN = 30

TS_RE = re.compile(r"timestamp=([0-9T:\-.]+Z)")


def log_path() -> Path:
    override = os.environ.get("OPENCODE_LOG")
    if override:
        return Path(override)
    return Path.home() / ".local" / "share" / "opencode" / "log" / "opencode.log"


def api(method: str, path: str, params: dict | None = None, data: object = None) -> object:
    """Call `opencode api <method> <path>` and return the `data` payload."""
    cmd = ["opencode", "api", method] + ([path] if path else [])
    for key, value in (params or {}).items():
        cmd += ["--param", f"{key}={value}"]
    if data is not None:
        cmd += ["--data", json.dumps(data)]
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=API_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"opencode api failed: {error}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(f"opencode api {method} {path} failed: {detail[-1] if detail else proc.returncode}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as error:
        raise RuntimeError(f"opencode api {method} {path} returned invalid JSON: {error}")
    if isinstance(payload, dict) and set(payload) == {"data"}:
        return payload["data"]
    return payload


def known_sessions(manifest: dict) -> dict[str, str]:
    """Map session ID to unit ID for every session the task recorded.

    Includes worker sessions, reviewer sessions and every recorded call. Pipeline
    sessions are roots, so they are task-owned without being in the caller subtree.
    """
    known: dict[str, str] = {}
    for uid, unit in (manifest.get("units") or {}).items():
        if unit.get("session"):
            known[unit["session"]] = uid
        for session in unit.get("reviewer_sessions") or []:
            known.setdefault(session, uid)
        for session in unit.get("critic_sessions") or []:
            known.setdefault(session, uid)
        for session in unit.get("pipeline_sessions") or []:
            known.setdefault(session, uid)
    for call in manifest.get("calls") or []:
        if call.get("session") and call.get("unit"):
            known.setdefault(call["session"], call["unit"])
    return known


def pipeline_sessions(manifest: dict) -> set[str]:
    """Sessions created by pipeline.py; roots are task-owned, not subtree-owned."""
    return {
        session
        for unit in (manifest.get("units") or {}).values()
        for session in (unit.get("pipeline_sessions") or [])
    }


def check_scope(manifest: dict, session: str, allow_foreign: bool) -> str | None:
    """Return the owning unit ID, or refuse a foreign session."""
    owner = known_sessions(manifest).get(session)
    if owner or allow_foreign:
        return owner
    raise ValueError(
        f"session {session} is not recorded in task {manifest.get('task')!r}; "
        "refusing to touch a session this task did not launch "
        "(pass --allow-foreign to override)"
    )


def parent_chain(session: str, depth: int = 12) -> list[str]:
    """Walk a session's ancestry via the API; returns [session, parent, ...]."""
    chain = [session]
    current = session
    for _ in range(depth):
        try:
            info = api("session.get", "", {"sessionID": current})
        except RuntimeError:
            break
        parent = info.get("parentID") if isinstance(info, dict) else None
        if not parent or parent in chain:
            break
        chain.append(parent)
        current = parent
    return chain


def check_caller(session: str, caller: str | None) -> None:
    """Refuse when the target session is outside the caller's subtree."""
    if not caller or caller == session:
        return
    chain = parent_chain(session)
    if caller not in chain:
        raise ValueError(
            f"session {session} is not in the caller's subtree (caller {caller}, "
            f"chain {' -> '.join(chain)}); pass --allow-foreign to override"
        )


def tail_lines(path: Path, limit: int) -> list[str]:
    """Read the last `limit` lines of a file without loading it whole."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            chunk = 65536
            data = b""
            while len(data.splitlines()) <= limit and size > 0:
                step = min(chunk, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
                if size == 0:
                    break
    except OSError as error:
        raise RuntimeError(f"cannot read log {path}: {error}")
    return data.decode("utf-8", "replace").splitlines()[-limit:]


def log_hits(session: str, lines: int, window_min: int) -> list[dict]:
    """Rate-limit log lines for one session inside the time window."""
    path = log_path()
    if not path.exists():
        return []
    now = datetime.now(timezone.utc)
    hits = []
    for line in tail_lines(path, lines):
        if session not in line or not tasklib.RATE_RE.search(line):
            continue
        match = TS_RE.search(line)
        at = tasklib.parse_time(match.group(1)) if match else None
        if at and (now - at).total_seconds() > window_min * 60:
            continue
        hits.append({"at": match.group(1) if match else None, "line": line[-300:]})
    return hits


def fetch_active() -> dict | None:
    """Fetch the live session map once; None on API failure."""
    try:
        active = api("get", "/api/session/active")
    except RuntimeError:
        return None
    return active if isinstance(active, dict) else {}


def job_age_min(job: dict, now: datetime) -> float | None:
    """Age of a background job in minutes, or None when unstamped."""
    started = (job.get("time") or {}).get("started")
    if not started:
        return None
    try:
        started_at = datetime.fromtimestamp(started / 1000, timezone.utc)
    except (OSError, OverflowError, TypeError, ValueError):
        return None
    return (now - started_at).total_seconds() / 60.0


def session_live(session: str, active: dict | None = None) -> dict:
    """Live state for one session: running flag, model, parent, activity.

    Pass a cached active map to avoid one API call per unit (N+1 stalls the
    plugin past its 120s cap on large tasks).
    """
    if active is None:
        active = fetch_active()
        if active is None:
            return {"session": session, "live": "unknown", "error": "active lookup failed"}
    running = isinstance(active, dict) and session in active
    try:
        info = api("session.get", "", {"sessionID": session})
    except RuntimeError as error:
        return {
            "session": session,
            "live": "running" if running else "unknown",
            "error": str(error),
        }
    if not isinstance(info, dict):
        return {"session": session, "live": "running" if running else "unknown"}
    model = info.get("model") or {}
    time = info.get("time") or {}
    return {
        "session": session,
        "live": "running" if running else "idle",
        "model": f"{model.get('providerID')}/{model.get('id')}#{model.get('variant') or 'none'}"
        if model.get("id")
        else None,
        "parent": info.get("parentID"),
        "agent": info.get("agent"),
        "title": info.get("title"),
        "busy": time.get("busy"),
        "idle": time.get("idle"),
        "outcome": info.get("outcome"),
        "cost": info.get("cost"),
    }


def message_hits(session: str, limit: int = 5) -> list[dict]:
    """Recent session messages matching the rate-limit pattern."""
    try:
        messages = api("get", f"/api/session/{session}/message")
    except RuntimeError:
        return []
    if not isinstance(messages, list):
        return []
    hits = []
    for message in messages[-limit:]:
        text = json.dumps(message)
        if tasklib.RATE_RE.search(text):
            hits.append(
                {
                    "id": message.get("id") if isinstance(message, dict) else None,
                    "excerpt": text[-300:],
                }
            )
    return hits


# ------------------------------------------------------------------ commands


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


# ------------------------------------------------------------------ CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="live state of task sessions and jobs")
    status.add_argument("--task", required=True)
    status.add_argument("--unit")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    probe = sub.add_parser("probe", help="detect live rate limits for task sessions")
    probe.add_argument("--task", required=True)
    probe.add_argument("--unit")
    probe.add_argument("--json", action="store_true")
    probe.add_argument("--log-lines", type=int, default=LOG_LINES_DEFAULT)
    probe.add_argument("--log-window", type=int, default=LOG_WINDOW_MIN)
    probe.add_argument("--record", action="store_true", help="record hits as rate-limit calls")
    probe.set_defaults(func=cmd_probe)

    orphans = sub.add_parser(
        "orphans", help="list running shell jobs whose owning session is idle"
    )
    orphans.add_argument("--task", required=True)
    orphans.add_argument("--json", action="store_true")
    orphans.add_argument("--all", action="store_true", help="scan every job on the server")
    orphans.add_argument(
        "--min-age", type=float, default=5.0, metavar="MIN", help="minimum job age (default 5)"
    )
    orphans.add_argument("--cancel", action="store_true", help="cancel each discovered orphan")
    orphans.add_argument(
        "--cancel-suspects", action="store_true",
        help="with --cancel, also cancel shells still owned by an active session (hung builds/tests)",
    )
    orphans.add_argument(
        "--reason", default="orphaned background shell", help="audit reason for --cancel"
    )
    orphans.add_argument("--allow-foreign", action="store_true")
    orphans.set_defaults(func=cmd_orphans)

    interrupt = sub.add_parser("interrupt", help="interrupt one task session")
    interrupt.add_argument("--task", required=True)
    group = interrupt.add_mutually_exclusive_group(required=True)
    group.add_argument("--unit")
    group.add_argument("--session")
    interrupt.add_argument("--reason", required=True)
    interrupt.add_argument("--caller", help="calling session; target must be in its subtree")
    interrupt.add_argument("--allow-foreign", action="store_true")
    interrupt.set_defaults(func=cmd_interrupt)

    cancel = sub.add_parser("cancel-job", help="cancel one background job")
    cancel.add_argument("--task", required=True)
    cancel.add_argument("--job", required=True)
    cancel.add_argument("--caller", help="calling session; job must be in its subtree")
    cancel.add_argument("--allow-foreign", action="store_true")
    cancel.set_defaults(func=cmd_cancel_job)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, json.JSONDecodeError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
