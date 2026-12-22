#!/usr/bin/env python3
"""Worker fix/resume loops for the pipeline with bounded policy fallbacks."""

from __future__ import annotations

from pathlib import Path

import agentapi
import supervision
import tasklib
from pipeline_support import (
    ModelUnavailable,
    PipelineError,
    check_launch,
    check_model_policy,
    collected_blocking_findings,
    extract_report,
    fix_prompt,
    git,
    tier_for,
    worker_contract_prompt,
)


class FixMixin:
    def fix_worker(self, uid: str, report: dict) -> None:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        problem = check_launch(manifest, uid, "worker") or check_model_policy(
            manifest, unit.get("model")
        )
        if problem:
            raise PipelineError(problem)
        session = unit.get("session")
        if not session:
            raise PipelineError("worker session is missing; cannot resume")
        model = unit.get("model") or ""
        resumed = int(unit.get("resume_calls") or 0)
        switched = int(unit.get("model_switches") or 0)
        if resumed >= 2:
            raise PipelineError("resume cap reached")
        if resumed == 0:
            target_model = model
        else:
            target_model = tasklib.next_variant(model)
            if not target_model:
                candidates = tasklib.reviewer_candidates(
                    None,
                    (manifest.get("policy") or {}).get("name", "default"),
                    role="worker",
                )
                target_model = next(
                    (item["model"] for item in candidates if item["base"] != tasklib.model_base(model)),
                    None,
                )
            if target_model and switched < 2:
                self.api.switch_model(session, target_model)
                self.store.update(
                    lambda m: m["units"][uid].update(
                        {
                            "model": target_model,
                            "implementer_family": tasklib.model_family(target_model),
                            "model_switches": switched + 1,
                        }
                    )
                )
                switched += 1
        self.store.update(
            lambda m: m["units"][uid].update({"resume_calls": resumed + 1})
        )
        fresh_session = False
        limited_bases: set[str] = set()
        limited_families: list[str] = []
        while True:
            active_model = target_model or model
            manifest = self.store.load()
            unit = manifest["units"][uid]
            problem = check_launch(manifest, uid, "worker") or check_model_policy(
                manifest, active_model
            )
            if problem:
                raise PipelineError(problem)
            reports = unit.get("reports") or []
            report_path = (
                str(tasklib.task_dir(self.task) / str(reports[-1])) if reports else None
            )
            findings = collected_blocking_findings(self.task, unit, report)
            prompt_text = fix_prompt(
                report,
                findings=findings,
                acceptance=list(unit.get("acceptance") or []),
                report_path=report_path,
            )
            if fresh_session:
                brief_path = self.brief_builder(
                    self.task,
                    uid,
                    "worker",
                    active_model,
                    tasklib.model_family(active_model) or unit.get("implementer_family"),
                )
                prompt_text = (
                    f"Read {brief_path} and follow it exactly. Worktree: {unit['worktree']}. "
                    f"You are running as {active_model}.\n\n{prompt_text}"
                )
            try:
                self.api.prompt(session, prompt_text)
                self.wait_session(
                    uid,
                    "worker",
                    active_model,
                    tasklib.model_family(active_model) or unit.get("implementer_family"),
                    session,
                )
                text = self.api.last_assistant_text(session)
                next_report = extract_report(text)
                usage = self.api.usage(session)
                break
            except supervision.SessionStalled as error:
                self.stop_and_record_stall(uid, "worker", active_model, session, error)
                if not self.consume_stall_retry(uid, "worker", error):
                    raise PipelineError(f"stall retry cap reached: {error}") from error
                manifest = self.store.load()
                unit = manifest["units"][uid]
                retries = int(unit.get("stall_retries") or 0)
                if retries >= 2:
                    target_model = self.escalate_worker_model(uid, active_model)
                manifest = self.store.load()
                unit = manifest["units"][uid]
                retry_model = target_model or model
                family = tasklib.model_family(retry_model) or unit.get("implementer_family")
                session = self.ensure_session_unit(uid, "worker", retry_model, family)
                unit = self.store.load()["units"][uid]
                fresh_session = True
                self.event(
                    uid,
                    "stalled_retry",
                    role="worker",
                    model=retry_model,
                    error=str(error),
                )
                continue
            except supervision.SessionRateLimited as error:
                self.handle_rate_limited(uid, "worker", active_model, session, error)
                limited_bases.add(tasklib.model_base(active_model))
                family = tasklib.model_family(active_model)
                if family:
                    limited_families.append(family)
                replacement = self.fallback_worker_model(
                    uid,
                    active_model,
                    tried_bases=limited_bases,
                    tried_families=limited_families,
                )
                if not replacement:
                    raise PipelineError(
                        f"worker fix rate limited with no allowed fallback: {error}"
                    ) from error
                target_model = replacement
                self.update_worker_model(uid, replacement)
                self.event(
                    uid,
                    "model_fallback",
                    role="worker",
                    model=replacement,
                    error=str(error),
                )
                session = self.ensure_session_unit(
                    uid, "worker", replacement, tasklib.model_family(replacement)
                )
                unit = self.store.load()["units"][uid]
                fresh_session = True
                continue
            except (agentapi.ApiError, OSError) as error:
                self.record_error(uid, "worker", target_model or model, session, str(error))
                raise PipelineError(f"worker resume failed: {error}") from error
        if not next_report:
            failure = None
            try:
                failure = self.api.failure(session)
            except agentapi.ApiError:
                failure = None
            message = (failure or {}).get("message") or "missing structured report"
            self.record_error(uid, "worker", target_model or model, session, message)
            if "unavailable" in message.lower():
                raise ModelUnavailable(f"{target_model or model} unavailable: {message}")
            raise PipelineError(f"worker resume returned no structured report: {message}")
        next_report = dict(next_report)
        next_report["unit"] = uid
        next_report["role"] = "worker"
        next_report["session"] = session
        if tasklib.SHA_RE.match(str(next_report.get("sha") or "")):
            code, full, _err = git(unit["worktree"], "rev-parse", str(next_report["sha"]))
            if code == 0 and tasklib.SHA_RE.match(full):
                next_report["sha"] = full
        next_report["usage"] = {
            "tokens_in": usage.get("tokens_in", 0),
            "tokens_out": usage.get("tokens_out", 0),
            "tokens_reasoning": usage.get("reasoning", 0),
            "cache_read": usage.get("cache_read", 0),
        }
        next_report["model"] = usage.get("model") or target_model or model
        next_report["tier"] = tier_for(next_report["model"])
        next_report["family"] = next_report.get("family") or tasklib.model_family(next_report["model"])
        self.store.ingest(next_report)

    # --------------------------------------------------------- worker contract

    def worker_contract_problems(self, uid: str, previous_sha: str | None = None) -> list[str]:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        worktree = unit.get("worktree")
        if not worktree or not Path(str(worktree)).is_dir():
            return ["worktree missing"]
        problems: list[str] = []
        code, head, err = git(str(worktree), "rev-parse", "HEAD")
        head = head.strip().lower()
        reported = str(unit.get("worker_sha") or "").strip().lower()
        if code != 0 or not tasklib.SHA_RE.match(head):
            problems.append(f"cannot resolve worktree HEAD: {err or head}")
        elif not reported:
            problems.append("worker DONE without a recorded HEAD SHA")
        elif head != reported:
            problems.append(f"worktree HEAD {head[:12]} != reported SHA {reported[:12]}")
        code, status, err = git(str(worktree), "status", "--porcelain")
        if code != 0:
            problems.append(f"cannot check worktree status: {err}")
        elif status.strip():
            count = len(status.strip().splitlines())
            problems.append(f"worktree dirty: {count} change(s)")
        if previous_sha and reported and reported == str(previous_sha).strip().lower():
            problems.append("fix produced no new commit")
        return problems

    def repair_worker_contract(self, uid: str, problems: list[str]) -> dict:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        session = unit.get("session")
        if not session:
            raise PipelineError("worker session is missing; cannot repair contract")
        model = unit.get("model") or ""
        family = unit.get("implementer_family")
        prompt_text = worker_contract_prompt(problems, list(unit.get("acceptance") or []))
        self.event(uid, "worker_contract", issues=problems)
        try:
            self.api.prompt(session, prompt_text)
            self.wait_session(uid, "worker", model, family, session)
        except supervision.SessionStalled as error:
            self.stop_and_record_stall(uid, "worker", model, session, error)
            raise PipelineError(f"worker contract repair stalled: {error}") from error
        except supervision.SessionRateLimited as error:
            self.handle_rate_limited(uid, "worker", model, session, error)
            raise PipelineError(f"worker contract repair rate limited: {error}") from error
        except (agentapi.ApiError, OSError) as error:
            self.record_error(uid, "worker", model, session, str(error))
            raise PipelineError(f"worker contract repair failed: {error}") from error
        text = self.api.last_assistant_text(session)
        report = extract_report(text)
        usage = self.api.usage(session)
        if not report:
            failure = None
            try:
                failure = self.api.failure(session)
            except agentapi.ApiError:
                failure = None
            message = (failure or {}).get("message") or "missing structured report"
            self.record_error(uid, "worker", model, session, message)
            raise PipelineError(f"worker contract repair returned no structured report: {message}")
        report = dict(report)
        report["unit"] = uid
        report["role"] = "worker"
        report["session"] = session
        if tasklib.SHA_RE.match(str(report.get("sha") or "")):
            code, full, _err = git(unit["worktree"], "rev-parse", str(report["sha"]))
            if code == 0 and tasklib.SHA_RE.match(full):
                report["sha"] = full
        report["usage"] = {
            "tokens_in": usage.get("tokens_in", 0),
            "tokens_out": usage.get("tokens_out", 0),
            "tokens_reasoning": usage.get("reasoning", 0),
            "cache_read": usage.get("cache_read", 0),
        }
        report["model"] = usage.get("model") or model
        report["tier"] = tier_for(report["model"])
        report["family"] = report.get("family") or tasklib.model_family(report["model"])
        self.store.ingest(report)
        return report

    def ensure_worker_contract(self, uid: str, previous_sha: str | None = None) -> None:
        checker = self.contract_checker or self.worker_contract_problems
        problems = checker(uid, previous_sha)
        if not problems:
            return
        self.repair_worker_contract(uid, problems)
        problems = checker(uid, previous_sha)
        if problems:
            raise PipelineError("worker contract still violated: " + "; ".join(problems))
        unit = self.store.load()["units"][uid]
        if unit.get("state") != "review_ready":
            raise PipelineError(f"worker contract repair ended in state {unit.get('state')}")

    def resume_active(self, uid: str) -> dict:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        if unit.get("state") in ("reviewing", "critiquing"):
            raise PipelineError(
                "unit is in review; inspect the reviewer/critic session with supervise.py "
                "before relaunching the review"
            )
        session = unit.get("session")
        if not session:
            raise PipelineError("active unit has no recorded worker session")
        model = unit.get("model") or ""
        try:
            self.wait_session(
                uid,
                "worker",
                model,
                unit.get("implementer_family"),
                session,
            )
        except supervision.SessionStalled as error:
            self.stop_and_record_stall(uid, "worker", model, session, error)
            if not self.consume_stall_retry(uid, "worker", error):
                raise PipelineError(f"stall retry cap reached: {error}") from error
            manifest = self.store.load()
            unit = manifest["units"][uid]
            retries = int(unit.get("stall_retries") or 0)
            target = model
            if retries >= 2:
                target = self.escalate_worker_model(uid, model)
            self.event(uid, "stalled_retry", role="worker", model=target, error=str(error))
            self.run_worker(uid)
            return self.run_unit(uid, resume=False)
        except supervision.SessionRateLimited as error:
            self.handle_rate_limited(uid, "worker", model, session, error)
            replacement = self.fallback_worker_model(uid, model)
            if not replacement:
                raise PipelineError(
                    f"active worker session rate limited with no allowed fallback: {error}"
                ) from error
            self.update_worker_model(uid, replacement)
            self.event(uid, "model_fallback", role="worker", model=replacement, error=str(error))
            self.run_worker(uid)
            return self.run_unit(uid, resume=False)
        text = self.api.last_assistant_text(session)
        report = extract_report(text)
        if not report:
            failure = None
            try:
                failure = self.api.failure(session)
            except agentapi.ApiError:
                failure = None
            message = (failure or {}).get("message") or "missing structured report"
            self.record_error(uid, "worker", unit.get("model"), session, message)
            raise PipelineError(f"active worker session has no structured report: {message}")
        usage = self.api.usage(session)
        report = dict(report)
        report["unit"] = uid
        report["role"] = "worker"
        report["session"] = session
        if tasklib.SHA_RE.match(str(report.get("sha") or "")):
            code, full, _err = git(unit["worktree"], "rev-parse", str(report["sha"]))
            if code == 0 and tasklib.SHA_RE.match(full):
                report["sha"] = full
        report["usage"] = {
            "tokens_in": usage.get("tokens_in", 0),
            "tokens_out": usage.get("tokens_out", 0),
            "tokens_reasoning": usage.get("reasoning", 0),
            "cache_read": usage.get("cache_read", 0),
        }
        report["model"] = usage.get("model") or unit.get("model")
        report["tier"] = tier_for(report["model"])
        report["family"] = report.get("family") or tasklib.model_family(report["model"])
        self.store.ingest(report)
        return self.run_unit(uid, resume=False)
