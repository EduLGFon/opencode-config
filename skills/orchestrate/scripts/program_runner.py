#!/usr/bin/env python3
"""Program runner lock, lease and quest sequencing."""

from __future__ import annotations

import fcntl
import os
import time

import agentapi
import supervision
import tasklib
from program_io import (
    ProgramError,
    append_event,
    leases_dir,
    load,
    now,
    program_dir,
    save,
)
from program_quest import SKILL_DIR, _run_quest, _summary_tail
from program_tasks import resolve_target_sha

DEFAULT_CHILD_SOFT_S = 900
DEFAULT_CHILD_HARD_S = 14400

class ProgramRunner:
    def __init__(
        self,
        slug: str,
        *,
        resume: bool = False,
        continue_independent: bool = False,
        max_concurrency: int = 4,
        pipeline_cmd: list[str] | None = None,
        child_soft_s: float | None = None,
        child_hard_s: float | None = None,
        cleanup: bool = False,
        api_factory=agentapi.AgentApi,
    ) -> None:
        self.slug = slug
        self.resume = resume
        self.continue_independent = continue_independent
        self.max_concurrency = max(1, int(max_concurrency))
        self.pipeline_cmd = pipeline_cmd
        self.cleanup = bool(cleanup)
        self.child_soft_s = float(
            child_soft_s
            if child_soft_s is not None
            else supervision.env_seconds("ORCHESTRATE_RUN_SOFT_SECONDS", DEFAULT_CHILD_SOFT_S)
        )
        self.child_hard_s = float(
            child_hard_s
            if child_hard_s is not None
            else supervision.env_seconds("ORCHESTRATE_QUEST_HARD_SECONDS", DEFAULT_CHILD_HARD_S)
        )
        self.api_factory = api_factory
        self._lock_handle = None
        self._lease_store: supervision.LeaseStore | None = None
        self._supervisor_lease = ""
        self._lease_updated_at = 0.0
        self._lease_key: tuple | None = None

    def acquire(self) -> None:
        path = program_dir(self.slug) / "program.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            handle.close()
            raise ProgramError("another program runner is running for this program")
        self._lock_handle = handle

    def release(self) -> None:
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_handle.close()
                self._lock_handle = None

    def _lease_start(self, program: dict) -> None:
        self._lease_store = supervision.LeaseStore(leases_dir(self.slug))
        self._supervisor_lease = f"supervisor-{os.getpid()}"
        self._lease_store.write(
            self._supervisor_lease,
            {
                "kind": "program-supervisor",
                "program": self.slug,
                "owner_pid": os.getpid(),
                "state": "active",
                "started_at": now(),
                "heartbeat_at": now(),
            },
        )

    def _lease_touch(self, **extra) -> None:
        if self._lease_store is None:
            return
        key = tuple(sorted(extra.items()))
        current = time.monotonic()
        if key == self._lease_key and current - self._lease_updated_at < 2.0:
            return
        self._lease_store.update(self._supervisor_lease, heartbeat_at=now(), **extra)
        self._lease_key = key
        self._lease_updated_at = current

    def _lease_end(self) -> None:
        if self._lease_store is not None:
            self._lease_store.remove(self._supervisor_lease)

    def run(self) -> dict:
        self.acquire()
        try:
            program = load(self.slug)
            self._lease_start(program)
            program["state"] = "running"
            save(program)
            start_sha = resolve_target_sha(program)
            results: list[dict] = []
            blocked_result: dict | None = None
            for quest in program.get("quests", []):
                if quest.get("state") in ("done", "skipped", "cancelled"):
                    continue
                deps = quest.get("depends_on") or []
                unmet = [
                    dep
                    for dep in deps
                    if next(
                        (q.get("state") for q in program.get("quests", []) if q.get("id") == dep),
                        None,
                    )
                    != "done"
                ]
                if unmet:
                    quest["state"] = "blocked"
                    quest["note"] = f"dependency not done: {', '.join(unmet)}"
                    save(program)
                    blocked_result = {
                        "program": self.slug,
                        "quest": quest["id"],
                        "state": "blocked",
                        "error": quest["note"],
                    }
                    results.append(blocked_result)
                    break
                if quest.get("state") == "active" and not self.resume:
                    raise ProgramError(
                        f"quest {quest['id']} is active; rerun with --resume"
                    )
                if quest.get("state") == "blocked" and not self.resume:
                    blocked_result = {
                        "program": self.slug,
                        "quest": quest["id"],
                        "state": "blocked",
                        "error": quest.get("note") or "quest is blocked",
                        "stop_card": str(program_dir(self.slug) / "stop-card.json"),
                    }
                    results.append(blocked_result)
                    break
                self._lease_touch(quest=quest["id"], task=quest.get("task"))
                quest_start = quest.get("start_sha") or start_sha
                outcome = _run_quest(
                    program,
                    quest,
                    start_sha=quest_start,
                    resume=self.resume,
                    max_concurrency=self.max_concurrency,
                    pipeline_cmd=self.pipeline_cmd,
                    child_soft_s=self.child_soft_s,
                    child_hard_s=self.child_hard_s,
                    cleanup_worktrees=self.cleanup,
                    api_factory=self.api_factory,
                    supervisor_touch=self._lease_touch,
                )
                results.append(outcome)
                if outcome.get("state") == "done":
                    start_sha = outcome.get("final_sha") or start_sha
                    continue
                blocked_result = outcome
                if not self.continue_independent:
                    break
            quests = program.get("quests", [])
            open_quests = [
                quest for quest in quests if quest.get("state") not in ("done", "skipped", "cancelled")
            ]
            program["state"] = "done" if not open_quests else "blocked"
            save(program)
            done = sum(1 for quest in quests if quest.get("state") == "done")
            result = {
                "program": self.slug,
                "ok": program["state"] == "done",
                "state": program["state"],
                "done": done,
                "total": len(quests),
                "target": (program.get("target") or {}).get("final_sha"),
                "quests": results,
            }
            if blocked_result:
                result["blocked"] = blocked_result
            append_event(
                self.slug,
                {"type": "run_end", "state": program["state"], "done": done, "total": len(quests)},
            )
            return result
        finally:
            self._lease_end()
            self.release()
