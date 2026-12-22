#!/usr/bin/env python3
"""Pipeline session leases, supervised waits and stall/rate-limit recovery."""

from __future__ import annotations

import os

import supervision
import tasklib
from pipeline_support import check_model_policy, cooling_families, tier_for, unavailable_families


class SessionSupervisionMixin:
    def lease_store(self) -> supervision.LeaseStore:
        return supervision.LeaseStore(tasklib.task_dir(self.task) / "leases")

    def hard_deadline_s(self, unit: dict) -> float:
        effort = unit.get("effort") or "medium"
        bound = tasklib.EFFORT_MINUTES.get(effort, 30)
        return max(60.0, float(bound) * 60.0 * 1.5)

    def wait_session(
        self,
        uid: str,
        role: str,
        model: str,
        family: str | None,
        session: str,
    ) -> str:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        hard_s = self.hard_deadline_s(unit)
        store = self.lease_store()
        lease_id = f"{self.task}-{uid}-{role}-{session}"
        progress_state = {"last_progress_at": supervision.now_iso()}
        store.write(
            lease_id,
            {
                "kind": "session",
                "task": self.task,
                "unit": uid,
                "role": role,
                "model": model,
                "family": family,
                "session": session,
                "owner_pid": os.getpid(),
                "heartbeat_at": supervision.now_iso(),
                "started_at": supervision.now_iso(),
                "soft_s": supervision.env_seconds(
                    "ORCHESTRATE_STALL_SOFT_SECONDS", supervision.DEFAULT_SOFT_SECONDS
                ),
                "hard_s": hard_s,
                "state": "active",
            },
        )

        def on_progress(event: dict) -> None:
            supervision.touch_heartbeat()
            updates = {"heartbeat_at": supervision.now_iso()}
            if event.get("event") in ("start", "progress"):
                progress_state["last_progress_at"] = supervision.now_iso()
                updates["last_progress_at"] = progress_state["last_progress_at"]
            store.update(lease_id, **updates)

        try:
            return self.api.wait(
                session,
                soft_s=None,
                hard_s=hard_s,
                on_progress=on_progress,
            )
        finally:
            store.remove(lease_id)

    def record_stall(
        self,
        uid: str,
        role: str,
        model: str,
        session: str,
        error: Exception,
        stop_result: dict,
    ) -> None:
        reason = str(error)[:500]

        def record(manifest: dict) -> None:
            unit = manifest["units"][uid]
            unit.setdefault("stalls", []).append(
                {
                    "at": tasklib.now(),
                    "role": role,
                    "model": model,
                    "session": session,
                    "reason": reason,
                    "actions": list(stop_result.get("actions") or []),
                    "cancelled_jobs": list(stop_result.get("cancelled_jobs") or []),
                    "errors": list(stop_result.get("errors") or []),
                }
            )
            tasklib.add_call(
                manifest,
                uid,
                role,
                model,
                tier_for(model),
                "stalled",
                session=session,
                error=reason,
            )

        self.store.update(record)
        self.event(
            uid,
            "session_stalled",
            role=role,
            session=session,
            model=model,
            error=reason,
            actions=stop_result.get("actions") or [],
            cancelled_jobs=stop_result.get("cancelled_jobs") or [],
        )

    def stop_and_record_stall(
        self,
        uid: str,
        role: str,
        model: str,
        session: str,
        error: Exception,
    ) -> dict:
        stop = supervision.stop_session(self.api, session, str(error))
        self.record_stall(uid, role, model, session, error, stop)
        return stop

    def handle_rate_limited(
        self,
        uid: str,
        role: str,
        model: str,
        session: str,
        error: Exception,
    ) -> dict:
        stop = supervision.stop_session(self.api, session, str(error))
        message = f"rate limit: {error}"
        self.record_error(uid, role, model, session, message)
        self.event(
            uid,
            "session_rate_limited",
            role=role,
            session=session,
            error=message,
            actions=stop.get("actions") or [],
            cancelled_jobs=stop.get("cancelled_jobs") or [],
        )
        return stop

    def fallback_worker_model(
        self,
        uid: str,
        current_model: str,
        *,
        tried_bases: set[str] | None = None,
        tried_families: list[str] | None = None,
    ) -> str | None:
        manifest = self.store.load()
        excluded_bases = set(tried_bases or [])
        excluded_bases.add(tasklib.model_base(current_model))
        excluded_families = list(tried_families or [])
        family = tasklib.model_family(current_model)
        if family:
            excluded_families.append(family)
        excluded_families.extend(cooling_families(manifest))
        excluded_families.extend(unavailable_families(manifest))
        candidates = tasklib.reviewer_candidates(
            None,
            (manifest.get("policy") or {}).get("name", "default"),
            exclude_families=list(dict.fromkeys(excluded_families)),
            role="worker",
        )
        for item in candidates:
            if item["base"] in excluded_bases:
                continue
            if check_model_policy(manifest, item["model"]) is None:
                return item["model"]
        return None

    def update_worker_model(self, uid: str, model: str) -> None:
        def record(manifest: dict) -> None:
            unit = manifest["units"][uid]
            unit["model"] = model
            unit["implementer_family"] = tasklib.model_family(model)

        self.store.update(record)

    def consume_stall_retry(self, uid: str, role: str, error: Exception) -> bool:
        outcome = {"allowed": False, "retries": 0}

        def record(manifest: dict) -> None:
            unit = manifest["units"][uid]
            retries = int(unit.get("stall_retries") or 0)
            outcome["retries"] = retries
            if retries >= 2:
                return
            unit["stall_retries"] = retries + 1
            outcome["allowed"] = True
            outcome["retries"] = retries + 1

        self.store.update(record)
        if not outcome["allowed"]:
            self.event(uid, "stall_cap", role=role, error=str(error))
        return bool(outcome["allowed"])

    def escalate_worker_model(self, uid: str, current: str) -> str:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        replacement: str | None = None
        cooling = cooling_families(manifest)
        next_model = tasklib.next_variant(current)
        if (
            next_model
            and tasklib.model_family(next_model) not in cooling
            and check_model_policy(manifest, next_model) is None
        ):
            replacement = next_model
        else:
            family = unit.get("implementer_family") or tasklib.model_family(current)
            excluded = [family] if family else []
            excluded.extend(cooling)
            excluded.extend(unavailable_families(manifest))
            candidates = [
                item
                for item in tasklib.reviewer_candidates(
                    None,
                    (manifest.get("policy") or {}).get("name", "default"),
                    exclude_families=list(dict.fromkeys(excluded)),
                    role="worker",
                )
                if item["base"] != tasklib.model_base(current)
            ]
            if candidates:
                replacement = candidates[0]["model"]
        if not replacement:
            return current

        def record(manifest_mut: dict) -> None:
            row = manifest_mut["units"][uid]
            row["model"] = replacement
            row["implementer_family"] = tasklib.model_family(replacement)

        self.store.update(record)
        self.event(uid, "model_escalated", model=replacement)
        return replacement

    def ensure_session_unit(self, uid: str, role: str, model: str, family: str | None) -> str:
        session = self.api.create_session(
            agent=role,
            model=model,
            directory=self.store.load()["units"][uid]["worktree"],
            title=f"{uid} {role}",
        )
        session_id = session["id"]

        def record(manifest: dict) -> None:
            unit = manifest["units"][uid]
            unit.setdefault("pipeline_sessions", []).append(session_id)
            if role == "worker":
                unit["session"] = session_id
                unit["state"] = "running"
                unit["model"] = model
                unit["implementer_family"] = family or tasklib.model_family(model)
                unit["started_at"] = unit.get("started_at") or tasklib.now()
            elif role == "critic":
                unit.setdefault("critic_sessions", []).append(session_id)
            else:
                unit.setdefault("reviewer_sessions", []).append(session_id)

        self.store.update(record)
        return session_id
