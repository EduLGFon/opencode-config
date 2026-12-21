#!/usr/bin/env python3
"""Global backup watchdog for orchestration leases.

The per-run supervisor is primary. This daemon is a dead-man switch for stale
leases whose owner died or stopped heartbeating: it kills recorded child process
groups, interrupts recorded sessions, cancels task shell jobs and writes an audit
event. Scope is strictly lease files under the orchestration root.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path

import agentapi
import programlib
import supervision
import tasklib

WATCHDOG_LOCK = Path("/tmp/opencode/orchestrate/watchdog.lock")


def lease_paths(root: Path) -> list[Path]:
    paths: list[Path] = []
    if not root.exists():
        return paths
    patterns = ["programs/*/leases/*.json", "*/leases/*.json"]
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            if path.name.startswith(".") or path in paths:
                continue
            paths.append(path)
    return paths


def _age_seconds(lease: dict, now: float) -> float | None:
    stamp = lease.get("heartbeat_at") or lease.get("updated_at") or lease.get("started_at")
    parsed = tasklib.parse_time(str(stamp)) if stamp else None
    if parsed is None:
        return None
    return now - parsed.timestamp()


def _record_event(root: Path, event: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {"at": supervision.now_iso(), **event}
    with (root / "watchdog-events.jsonl").open("a") as handle:
        handle.write(json.dumps(payload) + "\n")


def _set_program_blocked(program_slug: str | None, quest_id: str | None, task: str | None, reason: str) -> dict:
    result: dict = {}
    if not program_slug:
        return result
    try:
        program = programlib.load(program_slug)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as error:
        return {"error": str(error)}
    quest = next((q for q in program.get("quests", []) if q.get("id") == quest_id), None)
    if quest is not None and quest.get("state") == "active":
        quest["state"] = "blocked"
        quest["note"] = reason[:300]
        quest["ended_at"] = programlib.now()
    program["state"] = "blocked"
    programlib.save(program)
    if quest is not None:
        card = programlib.write_stop_card(program, quest, reason)
        result["stop_card"] = card["path"]
    elif not (programlib.program_dir(program_slug) / "stop-card.json").exists():
        card = programlib.write_stop_card(program, None, reason)
        result["stop_card"] = card["path"]
    return result


def scan(
    root: Path | str | None = None,
    *,
    stale_seconds: float = 300.0,
    now: float | None = None,
    alive_fn=supervision.pid_alive,
    kill_fn=supervision.kill_process_group,
    api_factory=None,
    dry_run: bool = False,
) -> dict:
    root_path = Path(root) if root else tasklib.ROOT
    current = time.time() if now is None else float(now)
    actions: list[dict] = []
    skipped: list[dict] = []
    api_client = None
    for path in lease_paths(root_path):
        try:
            lease = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(lease, dict):
            continue
        if lease.get("state") not in (None, "active", "running"):
            continue
        owner = lease.get("owner_pid")
        age = _age_seconds(lease, current)
        owner_dead = bool(owner) and not alive_fn(owner)
        stale_heartbeat = age is not None and age > stale_seconds
        if not owner_dead and not stale_heartbeat:
            skipped.append({"lease": str(path), "reason": "owner alive and heartbeat fresh"})
            continue
        kind = lease.get("kind")
        reward = {
            "lease": str(path),
            "kind": kind,
            "age_s": round(age, 1) if age is not None else None,
            "owner_dead": owner_dead,
            "action": "none",
        }
        reason = f"watchdog reaped stale {kind} lease (owner_dead={owner_dead}, age={age})"
        if dry_run:
            reward["action"] = "would_reap"
            actions.append(reward)
            continue
        if kind in ("run-child", "script"):
            pgid = lease.get("pgid") or lease.get("pid")
            killed = kill_fn(pgid, grace_s=2.0) if pgid else []
            reward["kill"] = killed
            reward["action"] = "killed_process_group"
            task = lease.get("task")
            if task:
                try:
                    if api_client is None:
                        api_client = (api_factory or agentapi.AgentApi)()
                    cleanup = programlib.cleanup_task_sessions(task, reason, api=api_client)
                    reward["cleanup"] = cleanup
                    programlib.mark_task_blocked(task, reason)
                except Exception as error:  # noqa: BLE001 - always report cleanup failure
                    reward["cleanup_error"] = str(error)
            reward.update(_set_program_blocked(lease.get("program"), lease.get("quest"), task, reason))
        elif kind == "session":
            task = lease.get("task")
            session = lease.get("session") or lease.get("lease_id")
            try:
                if api_client is None:
                    api_client = (api_factory or agentapi.AgentApi)()
                result = supervision.stop_session(api_client, session, reason)
                reward["stop"] = result
                reward["action"] = "stopped_session"
                if task and tasklib.manifest_path(task).exists():
                    tasklib.append_event(task, {"type": "watchdog_stop", "session": session, "reason": reason})
            except Exception as error:  # noqa: BLE001 - always report action failure
                reward["error"] = str(error)
                reward["action"] = "failed"
        elif kind == "program-supervisor":
            # Child leases carry the process groups; just retire the stale marker.
            reward["action"] = "marked_stale"
            reward.update(_set_program_blocked(lease.get("program"), None, None, reason))
        else:
            reward["action"] = "ignored_unknown_kind"
        actions.append(reward)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        _record_event(root_path, {"type": "reap", **reward})
    return {"root": str(root_path), "actions": actions, "skipped": skipped}


def _acquire_daemon_lock() -> object:
    WATCHDOG_LOCK.parent.mkdir(parents=True, exist_ok=True)
    handle = WATCHDOG_LOCK.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        handle.close()
        raise RuntimeError("another watchdog daemon is running")
    return handle


def daemon(interval_s: float = 10.0, root: Path | str | None = None) -> int:
    handle = _acquire_daemon_lock()
    stop = {"flag": False}

    def request_stop(_signum, _frame) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while not stop["flag"]:
            result = scan(root)
            if result["actions"]:
                print(json.dumps({"at": supervision.now_iso(), "actions": result["actions"]}))
                sys.stdout.flush()
            time.sleep(max(1.0, interval_s))
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan_cmd = sub.add_parser("scan", help="scan leases once and reap stale ones")
    scan_cmd.add_argument("--root", help="orchestration root")
    scan_cmd.add_argument("--stale-seconds", type=float, default=300.0)
    scan_cmd.add_argument("--dry-run", action="store_true")
    scan_cmd.add_argument("--json", action="store_true")
    daemon_cmd = sub.add_parser("daemon", help="run the single-instance backup watchdog")
    daemon_cmd.add_argument("--root", help="orchestration root")
    daemon_cmd.add_argument("--interval", type=float, default=10.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "daemon":
            return daemon(args.interval, args.root)
        root = Path(args.root) if args.root else None
        result = scan(root, stale_seconds=args.stale_seconds, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"watchdog scan {result['root']}: {len(result['actions'])} action(s)")
            for item in result["actions"]:
                print(f"- {item.get('lease')}: {item.get('action')}")
        return 1 if result["actions"] else 0
    except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
