#!/usr/bin/env python3
"""Deterministic unit/task pipeline for the orchestrate skill.

The pipeline owns the mechanical loop: worktree, brief, worker session, report
ingest, reviewer sessions, failure forwarding, gates, integration. It drives real
server sessions through the local API, so a script can do what the orchestrator
used to do turn by turn. The orchestrator only plans and handles exceptions.

Examples:
    pipeline.py run-unit --task demo --unit u1
    pipeline.py run-task --task demo --max-concurrency 4
"""

from __future__ import annotations

import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import agentapi
import supervision
import tasklib
from pipeline_cli import build_parser, main, summary_lines
from pipeline_fix import FixMixin
from pipeline_lifecycle import LifecycleMixin
from pipeline_roles import RolesMixin
from pipeline_sessions import SessionSupervisionMixin
from pipeline_support import (
    JSON_BLOCK,
    SKILL_DIR,
    ManifestStore,
    ModelStalled,
    ModelUnavailable,
    PipelineError,
    approved_tier,
    blocking_findings,
    check_budget,
    blocking_finding_keys,
    check_launch,
    check_model_policy,
    choose_critic,
    cooling_families,
    choose_implementer,
    choose_reviewer,
    default_brief_builder,
    default_gate_runner,
    default_integrator_factory,
    default_owner_gate,
    default_worktree_builder,
    extract_report,
    failing_commands,
    fix_prompt,
    git,
    normalize_model,
    paid_call_caps,
    tier_for,
    unavailable_families,
)

CONTINUE_STATES = {"planned", "ready", "review_ready", "critiquing", "passed", "changes_requested"}
ACTIVE_STATES = {"running", "reviewing", "critiquing"}
TERMINAL_STATES = tasklib.TERMINAL_STATES


class Pipeline(LifecycleMixin, SessionSupervisionMixin, RolesMixin, FixMixin):
    def cleanup_worktree(self, uid: str) -> dict:
        """Move a merged worktree to trash, only with a recorded owner approval."""
        manifest = self.store.load()
        unit = manifest["units"][uid]
        approvals = " ".join(
            str(item.get("scope", "")).lower() for item in manifest.get("approvals", [])
        )
        if "worktree cleanup" not in approvals:
            self.event(uid, "cleanup_skipped", error="no 'worktree cleanup' approval")
            return {"cleaned": False, "reason": "approval missing"}
        worktree = Path(str(unit.get("worktree") or ""))
        if not worktree.is_dir():
            return {"cleaned": False, "reason": "worktree missing"}
        trash = tasklib.task_dir(self.task) / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        destination = trash / f"{uid}-{stamp}"
        try:
            shutil.move(str(worktree), str(destination))
        except OSError as error:
            self.event(uid, "cleanup_failed", error=str(error))
            return {"cleaned": False, "reason": str(error)}
        repo = (manifest.get("target") or {}).get("repo")
        if repo and Path(str(repo)).is_dir():
            git(repo, "worktree", "prune")
        self.store.update(
            lambda m: m["units"][uid].update({"worktree_trashed": str(destination)})
        )
        self.event(uid, "cleanup", path=str(destination))
        return {"cleaned": True, "trashed_to": str(destination)}

    def integrate(self, uid: str) -> dict:
        with self.integration_lock:
            integ = self.integrator_factory(self.task, uid, self.store)
            result = integ.run()
        if not result.get("ok"):
            def block(manifest: dict) -> None:
                unit = manifest["units"][uid]
                if unit.get("state") != "blocked":
                    unit["state"] = "blocked"
                    unit["note"] = str(result.get("error") or "integration failed")[:300]

            self.store.update(block)
            raise PipelineError(str(result.get("error") or "integration failed"))
        if result.get("merged"):
            self.event(uid, "merged", merge_sha=result.get("merge_sha"))
            if self.cleanup:
                result["cleanup"] = self.cleanup_worktree(uid)
            return {"action": "merged", **result}
        self.event(uid, "passed")
        return {"action": "passed", **result}

    # --------------------------------------------------------------------- unit

    def note_review_failure(self, uid: str, report: dict) -> None:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        keys = blocking_finding_keys(report)
        previous = [str(item) for item in (unit.get("last_failed_findings") or [])]
        repeated = sorted(set(keys) & set(previous)) if keys and previous else []
        repeat = int(unit.get("repeat_failures") or 0) + 1 if repeated else 0

        def record(manifest_mut: dict) -> None:
            row = manifest_mut["units"][uid]
            row["last_failed_findings"] = keys
            row["repeat_failures"] = repeat

        self.store.update(record)
        if repeat >= 2:
            raise PipelineError(
                "repeated identical review findings; blocking unit: " + "; ".join(repeated[:3])
            )
        if repeat >= 1:
            self.event(uid, "repeat_failure", issues=repeated)

    def drive_reviews(
        self,
        uid: str,
        *,
        report: dict | None = None,
        exclude: list[str] | None = None,
    ) -> dict:
        def fixed() -> None:
            current = self.store.load()["units"][uid]
            state = current.get("state")
            if state in ("blocked", "noop", "discarded", "merged"):
                if state == "blocked":
                    self.store.update(
                        lambda m: m["units"][uid].update(
                            {"note": m["units"][uid].get("note") or "worker stopped after a fix"}
                        )
                    )
                raise PipelineError(f"worker stopped after a fix: {state}")
            if state == "review_ready" and not current.get("worker_sha"):
                raise PipelineError("worker DONE without a HEAD SHA")

        exclude = list(exclude or [])
        critic_exclude: list[str] = []
        rounds = int(self.store.load()["units"][uid].get("review_rounds") or 0)
        if report is not None:
            self.note_review_failure(uid, report)
            previous_sha = self.store.load()["units"][uid].get("worker_sha")
            self.fix_worker(uid, report)
            fixed()
            self.ensure_worker_contract(uid, previous_sha=previous_sha)
        else:
            self.ensure_worker_contract(uid)
        while rounds < self.max_rounds:
            manifest = self.store.load()
            unit = manifest["units"][uid]
            reviews_done = (
                bool(unit.get("worker_sha"))
                and len(tasklib.approved_review_families(unit))
                >= tasklib.required_reviews(unit)
            )
            if not reviews_done:
                review = self.review(uid, exclude)
                rounds += 1
                self.store.update(
                    lambda m: m["units"][uid].update({"review_rounds": rounds})
                )
                if review["action"] == "fix":
                    exclude = review.get("exclude", exclude)
                    if rounds >= self.max_rounds:
                        break
                    self.note_review_failure(uid, review["report"])
                    previous_sha = self.store.load()["units"][uid].get("worker_sha")
                    self.fix_worker(uid, review["report"])
                    fixed()
                    self.ensure_worker_contract(uid, previous_sha=previous_sha)
                    continue
            manifest = self.store.load()
            unit = manifest["units"][uid]
            mode = tasklib.critic_mode(manifest)
            if mode in ("required", "advisory"):
                critique = self.critique(uid, critic_exclude)
                if critique["action"] == "fix":
                    critic_exclude = critique.get("exclude", critic_exclude)
                    if rounds >= self.max_rounds:
                        break
                    self.note_review_failure(uid, critique["report"])
                    previous_sha = self.store.load()["units"][uid].get("worker_sha")
                    self.fix_worker(uid, critique["report"])
                    fixed()
                    self.ensure_worker_contract(uid, previous_sha=previous_sha)
                    continue
            ok, output = self.gate_runner(self.task, uid)
            if not ok:
                raise PipelineError("G2 gate failed after review: " + output)
            return self.integrate(uid)
        raise PipelineError("review round cap reached")

    def run_unit(self, uid: str, *, resume: bool = False) -> dict:
        manifest = self.store.load()
        unit = manifest["units"].get(uid)
        if not unit:
            return {"unit": uid, "action": "failed", "error": "unknown unit"}
        if unit.get("state") in TERMINAL_STATES:
            self.event(uid, unit["state"])
            result = {"unit": uid, "action": unit["state"]}
            if self.cleanup and unit.get("state") == "merged":
                result["cleanup"] = self.cleanup_worktree(uid)
            return result
        if unit.get("state") in ("ready", "running"):
            if not resume:
                return {
                    "unit": uid,
                    "action": "failed",
                    "error": "unit has an active session; inspect with supervise.py or rerun with --resume",
                }
            self.event(uid, "resume", state=unit.get("state"))
            try:
                return self.resume_active(uid)
            except (PipelineError, agentapi.ApiError, OSError, ValueError, KeyError) as error:
                self.event(uid, "blocked", error=str(error))
                self.store.update(
                    lambda m: m["units"][uid].update(
                        {"state": "blocked", "note": str(error)[:300]}
                    )
                )
                return {"unit": uid, "action": "blocked", "error": str(error)}
        self.event(uid, "start", state=unit.get("state"))
        try:
            if unit.get("state") == "passed":
                return {"unit": uid, **self.integrate(uid)}
            if unit.get("state") in ("review_ready", "reviewing", "critiquing"):
                return {"unit": uid, **self.drive_reviews(uid)}
            if unit.get("state") == "changes_requested":
                report = None
                for relative in reversed(unit.get("reports") or []):
                    path = tasklib.task_dir(self.task) / str(relative)
                    if not path.exists():
                        continue
                    try:
                        candidate = json.loads(path.read_text())
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(candidate, dict)
                        and candidate.get("role") in ("reviewer", "critic")
                        and candidate.get("status") == "FAIL"
                    ):
                        report = candidate
                        break
                if report is None:
                    reports = tasklib.latest_reports(self.task, unit)
                    report = reports.get("critic") or reports.get("reviewer")
                if not report:
                    raise PipelineError("changes_requested without a reviewer or critic report")
                return {"unit": uid, **self.drive_reviews(uid, report=report)}
            self.worktree_builder(self.store, self.task, uid)
            report = self.run_worker(uid)
            if report.get("status") == "NO-OP":
                self.event(uid, "noop")
                return {"unit": uid, "action": "noop"}
            if report.get("status") != "DONE":
                self.store.update(
                    lambda m: m["units"][uid].update(
                        {
                            "note": m["units"][uid].get("note")
                            or "worker reported " + str(report.get("status"))
                        }
                    )
                )
                self.event(uid, "blocked", error=report.get("notes") or report.get("status"))
                return {"unit": uid, "action": "blocked", "error": report.get("notes")}
            if not self.store.load()["units"][uid].get("worker_sha"):
                raise PipelineError("worker DONE without a HEAD SHA")
            return {"unit": uid, **self.drive_reviews(uid)}
        except (PipelineError, agentapi.ApiError, OSError, ValueError, KeyError) as error:
            self.event(uid, "blocked", error=str(error))
            self.store.update(
                lambda m: m["units"][uid].update(
                    {"state": "blocked", "note": str(error)[:300]}
                )
            )
            return {"unit": uid, "action": "blocked", "error": str(error)}

    # ---------------------------------------------------------------------- task

    def run_task(self, max_concurrency: int = 4, resume: bool = False) -> dict:
        self.acquire()
        try:
            results: dict[str, dict] = {}
            for _wave in range(100):
                manifest = self.store.load()
                units = manifest.get("units") or {}
                pending = {uid for uid, unit in units.items() if unit.get("state") not in TERMINAL_STATES}
                if not pending:
                    break
                blocked_deps = set()
                ready: list[str] = []
                for uid in sorted(pending):
                    unit = units[uid]
                    if unit.get("state") in ("ready", "running") and not resume:
                        return {
                            "task": self.task,
                            "ok": False,
                            "error": f"{uid} has an active session; inspect or use --resume",
                            "units": results,
                        }
                    deps = unit.get("depends_on") or []
                    unmet = [dep for dep in deps if units.get(dep, {}).get("state") not in ("merged", "noop")]
                    if unmet:
                        blocked_deps.add(uid)
                        continue
                    ready.append(uid)
                if not ready:
                    for uid in blocked_deps:
                        self.store.update(
                            lambda m, unit_id=uid: m["units"][unit_id].update(
                                {"state": "blocked", "note": "dependency not merged"}
                            )
                        )
                        results[uid] = {
                            "unit": uid,
                            "action": "blocked",
                            "error": "dependency not merged",
                        }
                    break
                selected: list[str] = []
                counts: dict[str, int] = {}
                for uid in ready:
                    model = units[uid].get("model") or "default"
                    base = tasklib.model_base(model) if model != "default" else "default"
                    tier = tasklib.model_tier(model) if model != "default" else 0
                    if tier in (0, 1) and counts.get(base, 0) >= 2:
                        continue
                    selected.append(uid)
                    counts[base] = counts.get(base, 0) + 1
                if not selected:
                    selected = [ready[0]]
                with ThreadPoolExecutor(max_workers=max(1, min(max_concurrency, 8))) as pool:
                    futures = {
                        pool.submit(self.run_unit, uid, resume=resume): uid for uid in selected
                    }
                    for future in as_completed(futures):
                        uid = futures[future]
                        try:
                            results[uid] = future.result()
                        except Exception as error:  # noqa: BLE001 - report, never hide
                            results[uid] = {"unit": uid, "action": "failed", "error": str(error)}
                self.persist()
            manifest = self.store.load()
            states = [unit.get("state") for unit in manifest.get("units", {}).values()]
            terminal = all(state in TERMINAL_STATES for state in states)
            ok = terminal and "blocked" not in states
            merged = sum(1 for state in states if state == "merged")
            owner_ok, owner_output = self.owner_gate(self.task)
            ok = ok and owner_ok
            return {
                "task": self.task,
                "ok": ok,
                "owner_ok": owner_ok,
                "owner_output": owner_output,
                "merged": merged,
                "units": results,
                "target": manifest.get("target", {}).get("final_sha"),
            }
        finally:
            self.release()


if __name__ == "__main__":
    sys.exit(main())
