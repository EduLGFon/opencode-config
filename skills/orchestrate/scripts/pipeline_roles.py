#!/usr/bin/env python3
"""Worker, reviewer and critic launch loops for the pipeline."""

from __future__ import annotations

import agentapi
import supervision
import tasklib
from pipeline_support import (
    ModelStalled,
    ModelUnavailable,
    PipelineError,
    check_launch,
    check_model_policy,
    choose_critic,
    choose_implementer,
    choose_reviewer,
    cooling_families,
    extract_report,
    git,
    normalize_model,
    tier_for,
    unavailable_families,
)


class RolesMixin:
    def launch(self, uid: str, role: str, model: str, family: str | None = None) -> dict:
        model = normalize_model(model)
        manifest = self.store.load()
        unit = manifest["units"][uid]
        problem = check_launch(manifest, uid, role)
        if problem:
            raise PipelineError(problem)
        session_id = self.ensure_session_unit(uid, role, model, family)
        self.event(uid, f"{role}_launched", session=session_id, model=model)
        try:
            if role in ("reviewer", "critic"):
                path = self.brief_builder(
                    self.task,
                    uid,
                    role,
                    unit.get("model"),
                    unit.get("implementer_family"),
                )
            else:
                path = self.brief_builder(self.task, uid, role, model, family)
            prompt = (
                f"Read {path} and follow it exactly. Worktree: {unit['worktree']}. "
                f"You are running as {model} (model family {family or tasklib.model_family(model)}). "
                "Reply with the structured JSON report as the last thing in your response."
            )
            self.api.prompt(session_id, prompt)
            self.wait_session(uid, role, model, family, session_id)
            text = self.api.last_assistant_text(session_id)
            report = extract_report(text)
            usage = self.api.usage(session_id)
        except supervision.SessionRateLimited as error:
            self.handle_rate_limited(uid, role, model, session_id, error)
            raise ModelUnavailable(f"{model} rate limited: {error}") from error
        except supervision.SessionStalled as error:
            self.stop_and_record_stall(uid, role, model, session_id, error)
            raise ModelStalled(
                str(error),
                role=role,
                model=model,
                session=session_id,
                family=family,
            ) from error
        except (agentapi.ApiError, OSError) as error:
            message = str(error)
            self.record_error(uid, role, model, session_id, message)
            lowered = message.lower()
            if any(token in lowered for token in ("unavailable", "usage limit", "quota", "rate limit", "429", "resource_exhausted")):
                raise ModelUnavailable(f"{model} unavailable: {message}") from error
            raise PipelineError(f"{role} session failed: {message}") from error

        if not report:
            failure = None
            try:
                failure = self.api.failure(session_id)
            except agentapi.ApiError:
                failure = None
            message = (failure or {}).get("message") or "missing structured report"
            self.record_error(uid, role, model, session_id, message)
            lowered = message.lower()
            if any(token in lowered for token in ("unavailable", "usage limit", "quota", "rate limit", "429", "resource_exhausted")):
                raise ModelUnavailable(f"{model} unavailable: {message}")
            raise PipelineError(f"{role} returned no structured report: {message}")
        report = dict(report)
        report["unit"] = uid
        report["role"] = role
        report["session"] = session_id
        if role == "worker" and tasklib.SHA_RE.match(str(report.get("sha") or "")):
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
        report["family"] = tasklib.model_family(report["model"]) or report.get("family")
        self.store.ingest(report)
        return report

    def record_error(self, uid: str, role: str, model: str, session: str, error: str) -> None:
        def record(manifest: dict) -> None:
            tasklib.add_call(
                manifest,
                uid,
                role,
                model,
                tier_for(model),
                "error",
                session=session,
                error=error[:500],
            )

        self.store.update(record)

    # ---------------------------------------------------------------------- worker

    def run_worker(self, uid: str) -> dict:
        manifest = self.store.load()
        unit = manifest["units"][uid]
        tried_bases: set[str] = set()
        tried_families: list[str] = []
        while True:
            model = choose_implementer(manifest, unit)
            if not model:
                raise PipelineError("no implementer model available in the active policy")
            problem = check_model_policy(manifest, model)
            if problem:
                raise PipelineError(problem)
            try:
                return self.launch(uid, "worker", model)
            except ModelUnavailable as error:
                tried_bases.add(tasklib.model_base(model))
                family = tasklib.model_family(model)
                if family:
                    tried_families.append(family)
                self.event(uid, "model_unavailable", model=model, error=str(error))
                candidates = [
                    item
                    for item in tasklib.reviewer_candidates(
                        None,
                        (manifest.get("policy") or {}).get("name", "default"),
                        exclude_families=list(
                            dict.fromkeys(
                                tried_families
                                + cooling_families(manifest)
                                + unavailable_families(manifest)
                            )
                        ),
                        role="worker",
                    )
                    if item["base"] not in tried_bases
                ]
                if not candidates:
                    raise PipelineError("no available implementer model left in the policy")
                replacement = candidates[0]["model"]

                def record(manifest_mut: dict) -> None:
                    row = manifest_mut["units"][uid]
                    row["model"] = replacement
                    row["implementer_family"] = tasklib.model_family(replacement)

                self.store.update(record)
                manifest = self.store.load()
                unit = manifest["units"][uid]
            except ModelStalled as error:
                if not self.consume_stall_retry(uid, "worker", error):
                    raise PipelineError(f"stall retry cap reached: {error}") from error
                manifest = self.store.load()
                unit = manifest["units"][uid]
                retries = int(unit.get("stall_retries") or 0)
                target = model
                if retries >= 2:
                    target = self.escalate_worker_model(uid, model)
                self.event(
                    uid,
                    "stalled_retry",
                    role="worker",
                    model=target,
                    error=str(error),
                )
                manifest = self.store.load()
                unit = manifest["units"][uid]

    # --------------------------------------------------------------------- review

    def review(self, uid: str, exclude: list[str] | None = None) -> dict:
        exclude = list(exclude or [])
        manifest = self.store.load()
        unit = manifest["units"][uid]
        while True:
            manifest = self.store.load()
            unit = manifest["units"][uid]
            needed = tasklib.required_reviews(unit)
            approved = tasklib.approved_review_families(unit)
            if len(approved) >= needed:
                return {"action": "pass", "approved": approved}
            candidate = choose_reviewer(manifest, unit, exclude + approved)
            if not candidate:
                cooling = cooling_families(manifest)
                detail = f"; cooling families: {', '.join(cooling)}" if cooling else ""
                raise PipelineError("no independent reviewer family available" + detail)
            exclude.append(candidate["family"])
            before = len(tasklib.approved_review_families(unit))
            try:
                report = self.launch(uid, "reviewer", candidate["model"], candidate["family"])
            except ModelUnavailable as error:
                self.event(uid, "model_unavailable", model=candidate["model"], error=str(error))
                continue
            except ModelStalled as error:
                if not self.consume_stall_retry(uid, "reviewer", error):
                    raise PipelineError(f"stall retry cap reached: {error}") from error
                self.event(uid, "stalled_retry", role="reviewer", model=candidate["model"], error=str(error))
                continue
            if report.get("status") == "PASS":
                unit = self.store.load()["units"][uid]
                if len(tasklib.approved_review_families(unit)) <= before:
                    raise PipelineError(
                        "reviewer PASS did not count; the report SHA is stale or missing"
                    )
                continue
            if report.get("status") == "BLOCKED":
                continue
            return {
                "action": "fix",
                "report": report,
                "family": candidate["family"],
                "exclude": exclude,
            }

    def critique(self, uid: str, exclude: list[str] | None = None) -> dict:
        exclude = list(exclude or [])
        while True:
            manifest = self.store.load()
            unit = manifest["units"][uid]
            mode = tasklib.critic_mode(manifest)
            if mode == "off":
                return {"action": "pass", "mode": mode}
            approved = tasklib.approved_critic_families(unit)
            if approved:
                return {"action": "pass", "approved": approved}
            candidate = choose_critic(manifest, unit, exclude)
            if not candidate:
                cooling = cooling_families(manifest)
                detail = f"; cooling families: {', '.join(cooling)}" if cooling else ""
                raise PipelineError("no independent critic family available" + detail)
            exclude.append(candidate["family"])
            before = len(tasklib.approved_critic_families(unit))
            try:
                report = self.launch(uid, "critic", candidate["model"], candidate["family"])
            except ModelUnavailable as error:
                self.event(uid, "model_unavailable", model=candidate["model"], error=str(error))
                continue
            except ModelStalled as error:
                if not self.consume_stall_retry(uid, "critic", error):
                    raise PipelineError(f"stall retry cap reached: {error}") from error
                self.event(uid, "stalled_retry", role="critic", model=candidate["model"], error=str(error))
                continue
            if report.get("status") == "PASS":
                unit = self.store.load()["units"][uid]
                if len(tasklib.approved_critic_families(unit)) <= before:
                    raise PipelineError(
                        "critic PASS did not count; the report SHA is stale or missing"
                    )
                continue
            if report.get("status") == "BLOCKED":
                continue
            if mode == "advisory":
                self.event(uid, "critic_advisory", family=candidate["family"])
                return {"action": "pass", "advisory": True}
            return {
                "action": "fix",
                "report": report,
                "family": candidate["family"],
                "exclude": exclude,
            }
