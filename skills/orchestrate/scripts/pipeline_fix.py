#!/usr/bin/env python3
"""Worker fix/resume loops for the pipeline with bounded policy fallbacks."""

from __future__ import annotations

import agentapi
import supervision
import tasklib
from pipeline_support import (
    ModelUnavailable,
    PipelineError,
    check_launch,
    check_model_policy,
    extract_report,
    fix_prompt,
    git,
    tier_for,
)


class FixMixin:
    def fix_worker(self, uid: str, report: dict, resumed: int, switched: int) -> tuple[int, int]:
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
        if resumed >= 2:
            raise PipelineError("resume cap reached")
        if resumed == 0:
            target_model = model
        else:
            target_model = tasklib.next_variant(model)
            if not target_model:
                candidates = tasklib.reviewer_candidates(
                    None, (manifest.get("policy") or {}).get("name", "default")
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
                        }
                    )
                )
                switched += 1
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
            prompt_text = fix_prompt(report)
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
        return resumed + 1, switched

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
