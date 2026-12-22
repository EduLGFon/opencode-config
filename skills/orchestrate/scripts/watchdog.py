#!/usr/bin/env python3
"""Global backup watchdog for orchestration leases.

The per-run supervisor is primary. This daemon is a dead-man switch for stale
leases whose owner died or stopped heartbeating: it kills recorded child process
groups, interrupts recorded sessions, cancels task shell jobs and writes an audit
event. It also scans active manifests for stale recorded sessions that have no
fresh lease, checks server liveness and stops any that are still live.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import tempfile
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


def manifest_paths(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [path for path in sorted(root.glob("*/task.json")) if path.is_file()]


def _unit_sessions(manifest: dict, uid: str, unit: dict) -> list[str]:
    sessions: list[str] = []
    candidates = [unit.get("session")]
    for key in ("reviewer_sessions", "critic_sessions"):
        values = unit.get(key) or []
        if isinstance(values, list) and values:
            candidates.append(values[-1])
    if not unit.get("session"):
        pipeline = unit.get("pipeline_sessions") or []
        if isinstance(pipeline, list) and pipeline:
            candidates.append(pipeline[-1])
    for session in candidates:
        if isinstance(session, str) and session and session not in sessions:
            sessions.append(session)
    return sessions


def _unit_age_seconds(manifest: dict, unit: dict, now: float) -> float | None:
    stamp = unit.get("started_at") or manifest.get("updated_at") or manifest.get("created_at")
    parsed = tasklib.parse_time(str(stamp)) if stamp else None
    if parsed is None:
        return None
    return now - parsed.timestamp()


def _active_sessions(api_client, cache: dict) -> set[str] | None:
    if "sessions" in cache:
        return cache["sessions"]
    result: set[str] | None = None
    active_fn = getattr(api_client, "active_sessions", None)
    if callable(active_fn):
        try:
            data = active_fn()
        except Exception:  # noqa: BLE001 - fail closed when live state is unknown
            data = None
        if isinstance(data, dict):
            result = set(data)
        elif isinstance(data, list):
            result = {str(item) for item in data}
    if result is None:
        call = getattr(api_client, "call", None)
        if callable(call):
            try:
                data = call("get", "/api/session/active", timeout=10)
            except Exception:  # noqa: BLE001 - fail closed when live state is unknown
                data = None
            if isinstance(data, dict):
                result = set(data)
            elif isinstance(data, list):
                result = {str(item) for item in data}
    cache["sessions"] = result
    return result


def _session_live(api_client, session: str, cache: dict) -> bool | None:
    active = _active_sessions(api_client, cache)
    if active is not None:
        return session in active
    info_fn = getattr(api_client, "session", None)
    if callable(info_fn):
        try:
            info = info_fn(session)
        except Exception:  # noqa: BLE001 - unknown treatment blocks reaping
            return None
        if isinstance(info, dict):
            return info.get("outcome") not in supervision.TERMINAL_OUTCOMES
    return None


def _save_manifest(path: Path, manifest: dict) -> None:
    manifest["updated_at"] = tasklib.now()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".task.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _append_task_event(path: Path, event: dict) -> None:
    payload = {"at": tasklib.now(), **event}
    with (path.parent / "events.jsonl").open("a") as handle:
        handle.write(json.dumps(payload) + "\n")


def _block_manifest_unit(task: str | None, uid: str | None, reason: str) -> dict:
    if not task or not uid:
        return {}
    if not tasklib.SLUG_RE.match(task):
        return {"unit": uid, "block_error": "invalid task slug"}
    path = tasklib.manifest_path(task)
    if not path.exists():
        return {"unit": uid, "block_error": "task manifest missing"}
    manifest = tasklib.load(task)
    unit = (manifest.get("units") or {}).get(uid)
    if not isinstance(unit, dict):
        return {"unit": uid, "block_error": "unit not found"}
    if unit.get("state") not in tasklib.ACTIVE_STATES:
        return {"unit": uid, "unit_state": unit.get("state")}
    unit["state"] = "blocked"
    unit["note"] = reason[:300]
    unit["ended_at"] = tasklib.now()
    tasklib.save(task, manifest)
    tasklib.append_event(task, {"type": "watchdog_stop", "unit": uid, "reason": reason})
    return {"unit": uid, "unit_state": "blocked"}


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


def _scan_manifests(
    root_path: Path,
    *,
    current: float,
    stale_seconds: float,
    covered_tasks: set[str],
    covered_sessions: set[str],
    api_factory,
    dry_run: bool,
) -> tuple[list[dict], list[dict], dict | None]:
    actions: list[dict] = []
    skipped: list[dict] = []
    api_client = None
    live_cache: dict = {}
    stopped_sessions: set[str] = set()
    for path in manifest_paths(root_path):
        try:
            manifest = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        manifest = tasklib.migrate_manifest(manifest)
        task = str(manifest.get("task") or path.parent.name)
        if task in covered_tasks:
            skipped.append({"manifest": str(path), "task": task, "reason": "covered by active lease"})
            continue
        units = manifest.get("units") or {}
        if not isinstance(units, dict):
            continue
        for uid, unit in units.items():
            if not isinstance(unit, dict) or unit.get("state") not in tasklib.ACTIVE_STATES:
                continue
            sessions = [
                session
                for session in _unit_sessions(manifest, str(uid), unit)
                if session not in covered_sessions
            ]
            if not sessions:
                skipped.append(
                    {
                        "manifest": str(path),
                        "task": task,
                        "unit": uid,
                        "reason": "no uncovered recorded session",
                    }
                )
                continue
            age = _unit_age_seconds(manifest, unit, current)
            if age is None or age <= stale_seconds:
                skipped.append(
                    {
                        "manifest": str(path),
                        "task": task,
                        "unit": uid,
                        "age_s": round(age, 1) if age is not None else None,
                        "reason": "fresh manifest age",
                    }
                )
                continue
            if api_client is None:
                try:
                    api_client = (api_factory or agentapi.AgentApi)()
                except Exception as error:  # noqa: BLE001 - report API startup failure
                    skipped.append(
                        {
                            "manifest": str(path),
                            "task": task,
                            "unit": uid,
                            "reason": f"api unavailable: {error}",
                        }
                    )
                    continue
            live: list[str] = []
            for session in sessions:
                state = _session_live(api_client, session, live_cache)
                if state is None:
                    skipped.append(
                        {
                            "manifest": str(path),
                            "task": task,
                            "unit": uid,
                            "session": session,
                            "reason": "session live check unavailable",
                        }
                    )
                    continue
                if state:
                    live.append(session)
            if not live:
                skipped.append(
                    {
                        "manifest": str(path),
                        "task": task,
                        "unit": uid,
                        "reason": "no live recorded session",
                    }
                )
                continue
            reason = (
                f"watchdog reaped stale manifest unit {task}/{uid} "
                f"(age={age:.1f}s, no active lease)"
            )
            reward = {
                "source": "manifest",
                "manifest": str(path),
                "task": task,
                "unit": uid,
                "kind": "manifest-session",
                "sessions": list(live),
                "age_s": round(age, 1),
                "action": "none",
            }
            if dry_run:
                reward["action"] = "would_reap"
                actions.append(reward)
                continue
            stops: list[dict] = []
            for session in live:
                if session in stopped_sessions:
                    continue
                try:
                    stops.append(supervision.stop_session(api_client, session, reason))
                except Exception as error:  # noqa: BLE001 - always report stop failures
                    stops.append({"session": session, "errors": [str(error)]})
                stopped_sessions.add(session)
            reward["stop"] = stops
            if any(item.get("errors") for item in stops):
                reward["action"] = "stop_failed"
                actions.append(reward)
                _record_event(root_path, {"type": "reap", **reward})
                continue
            reward["action"] = "stopped_manifest_sessions"
            unit["state"] = "blocked"
            unit["note"] = reason[:300]
            unit["ended_at"] = tasklib.now()
            _save_manifest(path, manifest)
            _append_task_event(
                path,
                {"type": "watchdog_stop", "unit": uid, "sessions": live, "reason": reason},
            )
            quest = manifest.get("quest") if isinstance(manifest.get("quest"), dict) else {}
            if quest.get("program"):
                try:
                    reward.update(
                        _set_program_blocked(
                            str(quest.get("program")),
                            str(quest.get("id") or ""),
                            task,
                            reason,
                        )
                    )
                except Exception as error:  # noqa: BLE001 - always report cleanup failure
                    reward["program_error"] = str(error)
            actions.append(reward)
            _record_event(root_path, {"type": "reap", **reward})
    return actions, skipped, api_client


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
    covered_tasks: set[str] = set()
    covered_sessions: set[str] = set()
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
        kind = lease.get("kind")
        owner = lease.get("owner_pid")
        age = _age_seconds(lease, current)
        owner_dead = bool(owner) and not alive_fn(owner)
        stale_heartbeat = age is not None and age > stale_seconds
        if not owner_dead and not stale_heartbeat:
            if kind in ("run-child", "script", "program-supervisor") and lease.get("task"):
                covered_tasks.add(str(lease["task"]))
            session_marker = lease.get("session") or lease.get("lease_id")
            if session_marker:
                covered_sessions.add(str(session_marker))
            skipped.append({"lease": str(path), "reason": "owner alive and heartbeat fresh"})
            continue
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
                if result.get("errors"):
                    reward["action"] = "stop_failed"
                else:
                    reward["action"] = "stopped_session"
                    if task and tasklib.manifest_path(task).exists():
                        tasklib.append_event(
                            task,
                            {"type": "watchdog_stop", "session": session, "reason": reason},
                        )
                    reward.update(_block_manifest_unit(task, lease.get("unit"), reason))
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
        if reward.get("action") not in ("stop_failed", "failed"):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        _record_event(root_path, {"type": "reap", **reward})
    manifest_actions, manifest_skipped, manifest_api = _scan_manifests(
        root_path,
        current=current,
        stale_seconds=stale_seconds,
        covered_tasks=covered_tasks,
        covered_sessions=covered_sessions,
        api_factory=api_factory,
        dry_run=dry_run,
    )
    if manifest_api is not None and api_client is None:
        api_client = manifest_api
    actions.extend(manifest_actions)
    skipped.extend(manifest_skipped)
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
