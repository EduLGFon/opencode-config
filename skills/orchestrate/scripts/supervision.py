#!/usr/bin/env python3
"""Deterministic supervision: leases, bounded process groups and session waits.

No LLM waits or polls. A supervisor process owns a lease per long-running
operation, redirects child output to files and kills the whole process group on
timeout. Agent sessions are monitored through server activity with two bounds:
a soft no-progress window and a hard wall-clock deadline.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


DEFAULT_SOFT_SECONDS = 300
DEFAULT_HARD_SECONDS = 3600
DEFAULT_GRACE_SECONDS = 30
DEFAULT_POLL_SECONDS = 1.0
TERMINAL_OUTCOMES = {"succeeded", "failed", "cancelled"}


class SessionStalled(RuntimeError):
    """A session made no progress beyond its soft and hard bounds."""

    def __init__(self, reason: str, *, session: str | None = None, evidence: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.session = session
        self.evidence = evidence or {}


class SessionRateLimited(RuntimeError):
    """A silent session was classified as rate-limited, not stalled."""

    def __init__(self, message: str, *, session: str | None = None):
        super().__init__(message)
        self.session = session


class ProcessTimeout(RuntimeError):
    """A supervised script or command exceeded its hard deadline."""

    def __init__(self, reason: str, *, exit_code: int = 124, output: str = ""):
        super().__init__(reason)
        self.exit_code = exit_code
        self.output = output


def env_seconds(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    return max(1, value)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def heartbeat_path(root: Path | str | None = None) -> Path | None:
    value = os.environ.get("ORCHESTRATE_HEARTBEAT")
    if value:
        return Path(value)
    return None


def touch_heartbeat(path: Path | str | None = None) -> None:
    target = Path(path) if path else heartbeat_path()
    if target is None:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(now_iso() + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------- leases


class LeaseStore:
    """Atomic lease files under one directory (task/leases or program/leases)."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def path_for(self, lease_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in lease_id)
        return self.directory / f"{safe}.json"

    def write(self, lease_id: str, lease: dict) -> Path:
        path = self.path_for(lease_id)
        payload = dict(lease)
        payload["lease_id"] = lease_id
        payload.setdefault("created_at", now_iso())
        payload["updated_at"] = now_iso()
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".lease.", suffix=".json")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return path

    def update(self, lease_id: str, **fields: Any) -> dict:
        path = self.path_for(lease_id)
        current = self.read(lease_id) or {"lease_id": lease_id}
        current.update(fields)
        self.write(lease_id, current)
        return current

    def read(self, lease_id: str) -> dict | None:
        path = self.path_for(lease_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def remove(self, lease_id: str) -> None:
        path = self.path_for(lease_id)
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def list(self) -> list[dict]:
        return list_leases(self.directory)


def list_leases(directory: Path | str) -> list[dict]:
    root = Path(directory)
    if not root.exists():
        return []
    rows: list[dict] = []
    for path in sorted(root.glob("*.json")):
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            payload.setdefault("_path", str(path))
            rows.append(payload)
    return rows


def pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ------------------------------------------------------------ process groups


def _read_tail(path: Path, limit: int = 200_000) -> str:
    try:
        data = path.read_text(errors="replace")
    except OSError:
        return ""
    return data[-limit:]


def kill_process_group(pgid: int | None, *, grace_s: float = 2.0, clock=time.monotonic, sleep=time.sleep) -> list[str]:
    """SIGTERM then SIGKILL a process group; never signals our own group."""
    actions: list[str] = []
    if not isinstance(pgid, int) or pgid <= 1:
        return actions
    if pgid == os.getpgrp():
        return ["refused: own process group"]
    try:
        os.killpg(pgid, signal.SIGTERM)
        actions.append("SIGTERM")
    except ProcessLookupError:
        return actions
    except OSError as error:
        return [f"SIGTERM failed: {error}"]
    deadline = clock() + max(0.0, grace_s)
    while clock() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return actions
        except OSError:
            break
        sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
        actions.append("SIGKILL")
    except ProcessLookupError:
        pass
    except OSError as error:
        actions.append(f"SIGKILL failed: {error}")
    return actions


def run_process_group(
    cmd: str | list[str],
    *,
    cwd: Path | str | None = None,
    shell: bool = False,
    timeout_s: float = 120.0,
    grace_s: float = 2.0,
    env: dict | None = None,
    log_dir: Path | str | None = None,
    heartbeat: Path | str | None = None,
    poll_s: float = 0.05,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """Run a command in its own process group with file output and a hard cap.

    Output goes to files, never pipes, so grandchildren cannot keep the caller
    blocked after the direct child exits. A timeout kills the entire group.
    """
    workdir = Path(cwd) if cwd else Path.cwd()
    if log_dir:
        log_dir_path = Path(log_dir)
    else:
        base = Path("/tmp/opencode")
        base.mkdir(parents=True, exist_ok=True)
        log_dir_path = Path(tempfile.mkdtemp(prefix="orch-run-", dir=str(base)))
    log_dir_path.mkdir(parents=True, exist_ok=True)
    stdout_path = log_dir_path / "stdout.log"
    stderr_path = log_dir_path / "stderr.log"
    started = clock()
    with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(workdir),
            "stdout": stdout_file,
            "stderr": stderr_file,
            "start_new_session": True,
            "env": env if env is not None else os.environ.copy(),
        }
        if shell:
            popen_kwargs["executable"] = "/bin/bash"
        proc = subprocess.Popen(cmd, shell=shell, **popen_kwargs)
        pgid = proc.pid
        timed_out = False
        while True:
            code = proc.poll()
            if code is not None:
                break
            touch_heartbeat(heartbeat)
            if clock() - started >= timeout_s:
                timed_out = True
                actions = kill_process_group(pgid, grace_s=grace_s, clock=clock, sleep=sleep)
                try:
                    proc.wait(timeout=grace_s + 1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
                code = 124
                break
            sleep(min(poll_s, max(0.01, timeout_s - (clock() - started))))
        stdout = _read_tail(stdout_path)
        stderr = _read_tail(stderr_path)
        return {
            "exit": code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_s": round(clock() - started, 3),
            "timed_out": timed_out,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "pid": proc.pid,
            "pgid": pgid,
        }


# ------------------------------------------------------------ session activity


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        return number / 1000.0 if number > 1e11 else number
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _collect_time(value: Any, out: list[float]) -> None:
    if isinstance(value, dict):
        time_obj = value.get("time")
        if isinstance(time_obj, dict):
            for key in ("started", "created", "updated", "completed", "finished", "busy", "idle"):
                stamp = _epoch(time_obj.get(key))
                if stamp:
                    out.append(stamp)
        elif _epoch(time_obj) is not None:
            out.append(_epoch(time_obj))
        for key in ("createdAt", "updatedAt", "timestamp", "startedAt", "finishedAt"):
            stamp = _epoch(value.get(key))
            if stamp:
                out.append(stamp)


def _file_mtime_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return Path(value).stat().st_mtime
    except OSError:
        return None


def latest_activity(
    info: dict | None = None,
    messages: list | None = None,
    jobs: list | None = None,
    session: str | None = None,
) -> float | None:
    stamps: list[float] = []
    if isinstance(info, dict):
        _collect_time(info, stamps)
    for message in messages or []:
        _collect_time(message, stamps)
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        if session and job.get("sessionID") != session and job.get("childSessionID") != session:
            continue
        _collect_time(job, stamps)
        for key in ("outputPath", "logPath", "outputFile"):
            stamp = _file_mtime_epoch(job.get(key))
            if stamp:
                stamps.append(stamp)
    return max(stamps) if stamps else None


def wait_for_session(
    *,
    session: str,
    active_fn: Callable[[], Any],
    info_fn: Callable[[], dict],
    messages_fn: Callable[[], list] | None = None,
    jobs_fn: Callable[[], list] | None = None,
    rate_limit_probe: Callable[[], str | None] | None = None,
    soft_s: float | None = None,
    hard_s: float | None = None,
    grace_s: float | None = None,
    poll_s: float | None = None,
    on_progress: Callable[[dict], None] | None = None,
    clock=time.monotonic,
    wall_clock=time.time,
    sleep=time.sleep,
) -> str:
    """Wait until a session is idle, rate-limited or stalled.

    Raises SessionRateLimited or SessionStalled instead of waiting forever.
    """
    soft = float(soft_s if soft_s is not None else env_seconds("ORCHESTRATE_STALL_SOFT_SECONDS", DEFAULT_SOFT_SECONDS))
    hard = float(hard_s if hard_s is not None else env_seconds("ORCHESTRATE_STALL_HARD_SECONDS", DEFAULT_HARD_SECONDS))
    grace = float(grace_s if grace_s is not None else env_seconds("ORCHESTRATE_STALL_GRACE_SECONDS", DEFAULT_GRACE_SECONDS))
    interval = float(poll_s if poll_s is not None else DEFAULT_POLL_SECONDS)
    started_mono = clock()
    started_wall = wall_clock()
    last_progress = started_wall
    checked_soft = False
    soft_at: float | None = None
    if on_progress:
        on_progress({"event": "start", "session": session, "at": started_wall})

    while True:
        now_mono = clock()
        now_wall = wall_clock()
        active = active_fn()
        info = info_fn() or {}
        outcome = info.get("outcome")
        if outcome in TERMINAL_OUTCOMES:
            return str(outcome)
        if isinstance(active, dict) and session not in active:
            return "idle"
        messages: list = messages_fn() if messages_fn is not None else []
        messages = messages or []
        jobs: list = jobs_fn() if jobs_fn is not None else []
        jobs = jobs or []
        activity = latest_activity(info, messages, jobs, session=session)
        if activity and activity > last_progress:
            last_progress = activity
            checked_soft = False
            soft_at = None
            if on_progress:
                on_progress({"event": "progress", "session": session, "at": activity})
        else:
            if on_progress:
                on_progress({"event": "tick", "session": session, "at": now_wall})

        if now_mono - started_mono >= hard:
            raise SessionStalled(
                f"session {session} exceeded hard deadline {hard:.0f}s",
                session=session,
                evidence={
                    "idle_s": round(now_wall - last_progress, 1),
                    "hard_s": hard,
                    "outcome": outcome,
                },
            )
        idle = now_wall - last_progress
        if idle >= soft and not checked_soft:
            checked_soft = True
            soft_at = now_wall
            if rate_limit_probe is not None:
                limit_text = rate_limit_probe()
                if limit_text:
                    raise SessionRateLimited(limit_text, session=session)
        if checked_soft:
            if soft_at is None:
                soft_at = now_wall
            if now_wall - soft_at >= grace:
                raise SessionStalled(
                    f"session {session} made no progress for {idle:.0f}s "
                    f"(soft {soft:.0f}s + grace {grace:.0f}s)",
                    session=session,
                    evidence={
                        "idle_s": round(idle, 1),
                        "soft_s": soft,
                        "grace_s": grace,
                        "outcome": outcome,
                    },
                )
        sleep(interval)


# ------------------------------------------------------------ session actions


def stop_session(api: Any, session: str, reason: str = "") -> dict:
    """Interrupt a session and cancel its task-owned background shell jobs."""
    result: dict[str, Any] = {"session": session, "actions": [], "errors": [], "cancelled_jobs": []}
    interrupt = getattr(api, "interrupt", None)
    if callable(interrupt):
        try:
            interrupt(session)
            result["actions"].append("interrupt")
        except Exception as error:  # noqa: BLE001 - record every failure for the ledger
            result["errors"].append(f"interrupt: {error}")
    cancel_jobs = getattr(api, "cancel_session_jobs", None)
    if callable(cancel_jobs):
        try:
            cancelled = cancel_jobs(session)
            if isinstance(cancelled, list):
                result["cancelled_jobs"].extend(cancelled)
            if result["cancelled_jobs"]:
                result["actions"].append("cancel_jobs")
        except Exception as error:  # noqa: BLE001 - record every failure for the ledger
            result["errors"].append(f"cancel_jobs: {error}")
    result["reason"] = reason
    return result


# -------------------------------------------------------- supervised process


class SupervisedProcess:
    """A child process group owned by a supervisor lease and heartbeat file.

    The supervisor is a plain process with no LLM in the loop. A child that
    exits normally returns its records; a silent child past the soft bound or a
    child past the hard bound is killed as a whole process group.
    """

    def __init__(
        self,
        cmd: str | list[str],
        *,
        cwd: Path | str | None = None,
        shell: bool = False,
        env: dict | None = None,
        log_dir: Path | str,
        heartbeat: Path | str | None = None,
        soft_s: float = 900.0,
        hard_s: float = 14400.0,
        lease_store: LeaseStore | None = None,
        lease_id: str | None = None,
        lease_fields: dict | None = None,
        poll_s: float = 0.05,
        clock=time.monotonic,
        wall_clock=time.time,
        sleep=time.sleep,
    ) -> None:
        self.cmd = cmd
        self.cwd = Path(cwd) if cwd else Path.cwd()
        self.shell = shell
        self.env = dict(env) if env is not None else os.environ.copy()
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.stdout_path = self.log_dir / "stdout.log"
        self.stderr_path = self.log_dir / "stderr.log"
        self.heartbeat = Path(heartbeat) if heartbeat else None
        self.soft_s = float(soft_s)
        self.hard_s = float(hard_s)
        self.lease_store = lease_store
        self.lease_id = lease_id
        self.lease_fields = dict(lease_fields or {})
        self.poll_s = float(poll_s)
        self.clock = clock
        self.wall_clock = wall_clock
        self.sleep = sleep
        self.proc: subprocess.Popen | None = None
        self.pgid: int | None = None
        self._stdout = None
        self._stderr = None
        self._lease_update_interval = max(0.05, min(5.0, self.soft_s / 4.0))
        self._last_lease_update = 0.0
        if self.heartbeat is not None:
            self.env["ORCHESTRATE_HEARTBEAT"] = str(self.heartbeat)
            self.heartbeat.parent.mkdir(parents=True, exist_ok=True)
            self.heartbeat.write_text(now_iso() + "\n")

    def start(self) -> "SupervisedProcess":
        self._stdout = self.stdout_path.open("wb")
        self._stderr = self.stderr_path.open("wb")
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.cwd),
            "stdout": self._stdout,
            "stderr": self._stderr,
            "start_new_session": True,
            "env": self.env,
        }
        if self.shell:
            popen_kwargs["executable"] = "/bin/bash"
        self.proc = subprocess.Popen(self.cmd, shell=self.shell, **popen_kwargs)
        self.pgid = self.proc.pid
        self._lease_register()
        return self

    def _lease_register(self) -> None:
        if self.lease_store is None or not self.lease_id:
            return
        payload = {
            "kind": "run-child",
            "pid": self.proc.pid if self.proc else None,
            "pgid": self.pgid,
            "owner_pid": os.getpid(),
            "heartbeat_at": now_iso(),
            "started_at": now_iso(),
            "soft_s": self.soft_s,
            "hard_s": self.hard_s,
            "state": "active",
            **self.lease_fields,
        }
        self.lease_store.write(self.lease_id, payload)
        self._last_lease_update = self.clock()

    def _lease_touch(self) -> None:
        if self.lease_store is None or not self.lease_id:
            return
        now = self.clock()
        if now - self._last_lease_update < self._lease_update_interval:
            return
        self.lease_store.update(
            self.lease_id,
            heartbeat_at=now_iso(),
            progress_at=now_iso(),
        )
        self._last_lease_update = now

    def _last_progress(self, initial: float) -> float:
        stamps = [initial]
        if self.heartbeat is not None:
            try:
                stamps.append(self.heartbeat.stat().st_mtime)
            except OSError:
                pass
        for path in (self.stdout_path, self.stderr_path):
            try:
                stamps.append(path.stat().st_mtime)
            except OSError:
                pass
        return max(stamps)

    def wait(self, on_tick=None) -> dict:
        if self.proc is None:
            raise RuntimeError("SupervisedProcess.start() was not called")
        started = self.clock()
        initial_wall = self.wall_clock()
        if self.heartbeat is not None:
            try:
                initial_wall = max(initial_wall, self.heartbeat.stat().st_mtime)
            except OSError:
                pass
        timed_out = False
        timeout_reason = ""
        code = None
        try:
            while True:
                code = self.proc.poll()
                if code is not None:
                    break
                self._lease_touch()
                if on_tick is not None:
                    on_tick()
                now_mono = self.clock()
                if now_mono - started >= self.hard_s:
                    timed_out = True
                    timeout_reason = f"child exceeded hard deadline {self.hard_s:.0f}s"
                    break
                last_progress = self._last_progress(initial_wall)
                if self.wall_clock() - last_progress >= self.soft_s:
                    timed_out = True
                    timeout_reason = (
                        f"child made no progress for {self.soft_s:.0f}s "
                        f"(soft deadline)"
                    )
                    break
                self.sleep(self.poll_s)
            if timed_out:
                kill_process_group(self.pgid, clock=self.clock, sleep=self.sleep)
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=1)
                code = 124
        finally:
            self._stdout.close()
            self._stderr.close()
            if self.lease_store is not None and self.lease_id:
                self.lease_store.remove(self.lease_id)
        stdout = _read_tail(self.stdout_path)
        stderr = _read_tail(self.stderr_path)
        return {
            "exit": code,
            "timed_out": timed_out,
            "reason": timeout_reason,
            "duration_s": round(self.clock() - started, 3),
            "stdout": stdout,
            "stderr": stderr,
            "stdout_path": str(self.stdout_path),
            "stderr_path": str(self.stderr_path),
            "pid": self.proc.pid,
            "pgid": self.pgid,
        }

    def interrupt(self) -> list[str]:
        actions = kill_process_group(self.pgid, clock=self.clock, sleep=self.sleep)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return actions
