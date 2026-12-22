#!/usr/bin/env python3
"""Pipeline construction, lock, persisted state and event helpers."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading

import agentapi
import supervision
import tasklib
from pipeline_support import (
    ManifestStore,
    PipelineError,
    default_brief_builder,
    default_gate_runner,
    default_integrator_factory,
    default_owner_gate,
    default_worktree_builder,
)


class LifecycleMixin:
    def __init__(
        self,
        task: str,
        *,
        api=None,
        store=None,
        worktree_builder=None,
        brief_builder=None,
        gate_runner=None,
        integrator_factory=None,
        owner_gate=None,
        contract_checker=None,
        max_rounds: int = 3,
        lock: bool = True,
        cleanup: bool = False,
    ) -> None:
        self.task = task
        self.api = api or agentapi.AgentApi()
        self.store = store or ManifestStore(task)
        self.worktree_builder = worktree_builder or default_worktree_builder
        self.brief_builder = brief_builder or default_brief_builder
        self.gate_runner = gate_runner or default_gate_runner
        self.integrator_factory = integrator_factory or default_integrator_factory
        self.owner_gate = owner_gate or default_owner_gate
        self.contract_checker = contract_checker
        self.max_rounds = max_rounds
        self.lock = lock
        self.cleanup = cleanup
        self._lock_handle = None
        self.state_lock = threading.Lock()
        self.integration_lock = threading.Lock()
        self.state = {"task": task, "units": {}, "events": []}

    # ------------------------------------------------------------------ lifecycle

    def acquire(self) -> None:
        if not self.lock:
            return
        path = tasklib.task_dir(self.task) / "pipeline.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            handle.close()
            raise PipelineError("another pipeline is running for this task")
        self._lock_handle = handle

    def release(self) -> None:
        if self._lock_handle is None:
            return
        try:
            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._lock_handle.close()
            self._lock_handle = None

    def persist(self) -> None:
        payload = {**self.state, "updated_at": tasklib.now()}
        path = tasklib.task_dir(self.task) / "pipeline.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pipeline.", suffix=".json")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def event(self, uid: str | None, phase: str, **extra) -> None:
        supervision.touch_heartbeat()
        with self.state_lock:
            entry = {"at": tasklib.now(), "unit": uid, "phase": phase, **extra}
            self.state["events"].append(entry)
            states = self.state.setdefault("units", {})
            if uid:
                row = states.setdefault(uid, {})
                row["phase"] = phase
                if extra.get("session"):
                    if phase.startswith("reviewer"):
                        key = "reviewer_session"
                    elif phase.startswith("critic"):
                        key = "critic_session"
                    else:
                        key = "session"
                    row[key] = extra["session"]
                row.update(
                    {
                        key: value
                        for key, value in extra.items()
                        if key in ("model", "error", "action")
                    }
                )
                if phase in ("merged", "passed", "noop"):
                    row["error"] = None
            self.persist()
        tasklib.append_event(self.task, {"type": "pipeline", "unit": uid, "phase": phase, **extra})
