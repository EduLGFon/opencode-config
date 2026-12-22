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

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import agentapi
import brief
import integrate
import supervision
import tasklib

SKILL_DIR = Path(__file__).resolve().parent
JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
CONTINUE_STATES = {"planned", "ready", "review_ready", "critiquing", "passed", "changes_requested"}
ACTIVE_STATES = {"running", "reviewing", "critiquing"}
TERMINAL_STATES = tasklib.TERMINAL_STATES


class PipelineError(RuntimeError):
    """A stopped pipeline with a human-readable reason."""


class ModelUnavailable(PipelineError):
    """The provider rejected the session's model; try another family."""


class ModelStalled(PipelineError):
    """A session stalled; the caller decides whether a bounded retry fits."""

    def __init__(
        self,
        message: str,
        *,
        role: str = "",
        model: str | None = None,
        session: str | None = None,
        family: str | None = None,
    ) -> None:
        super().__init__(message)
        self.role = role
        self.model = model
        self.session = session
        self.family = family


class ManifestStore:
    """Thread-safe manifest access for one pipeline process."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.lock = threading.RLock()

    def load(self) -> dict:
        with self.lock:
            return tasklib.load(self.slug)

    def update(self, mutate):
        with self.lock:
            manifest = tasklib.load(self.slug)
            result = mutate(manifest)
            tasklib.save(self.slug, manifest)
            return result

    def ingest(self, report: dict) -> dict:
        with self.lock:
            return tasklib.ingest_report(self.slug, report)


def extract_report(text: str) -> dict | None:
    """Return the last valid structured report block, or None."""
    for match in reversed(JSON_BLOCK.findall(text or "")):
        try:
            report = json.loads(match)
        except json.JSONDecodeError:
            continue
        if isinstance(report, dict) and report.get("version") == 1 and report.get("role"):
            return report
    return None


def failing_commands(report: dict) -> list[dict]:
    return [
        command
        for command in report.get("commands", [])
        if isinstance(command, dict) and command.get("exit") not in (0, None)
    ]


def blocking_findings(report: dict) -> list[dict]:
    return [
        finding
        for finding in report.get("findings", [])
        if isinstance(finding, dict)
        and finding.get("severity") in ("blocker", "major")
    ]


def fix_prompt(report: dict) -> str:
    findings = blocking_findings(report)
    commands = failing_commands(report)
    lines = [
        "The review failed. Fix only these findings in this worktree, keep the",
        "owned paths and contracts unchanged, rerun the acceptance checks, commit,",
        "and reply with the structured JSON report.",
        "",
    ]
    if findings:
        lines.append("Findings:")
        for finding in findings[:20]:
            location = ""
            if finding.get("file"):
                location = f" {finding['file']}:{finding.get('line', 0)}"
            lines.append(f"- {finding.get('severity')}{location}: {finding.get('message')}")
    else:
        lines.append("Findings: reviewer returned FAIL with no blocker or major; inspect the diff.")
    if commands:
        lines.append("")
        lines.append("Failing commands:")
        for command in commands[:10]:
            lines.append(f"- {command.get('cmd')} (exit {command.get('exit')})")
    return "\n".join(lines)


def normalize_model(model: str) -> str:
    base = tasklib.model_base(model)
    variant = model.split("#", 1)[1] if "#" in model else None
    return tasklib.model_ref(base, variant)


def tier_for(model: str | None) -> int:
    tier = tasklib.model_tier(model)
    return int(tier) if tier is not None else 0


def approved_tier(manifest: dict, tier: int) -> bool:
    scope = f"tier {tier}"
    return any(scope in str(item.get("scope", "")).lower() for item in manifest.get("approvals", []))


def check_budget(manifest: dict) -> str | None:
    budget = manifest.get("budget") or {}
    limit = budget.get("limit_usd")
    spent = float(budget.get("spent_usd") or 0.0)
    if limit is not None and spent >= float(limit):
        return f"budget exceeded: {spent:.4f} / {float(limit):.2f} USD"
    return None


def paid_call_caps(manifest: dict, uid: str) -> str | None:
    """Apply the paid-call caps from references/escalation.md."""
    policy = (manifest.get("policy") or {}).get("name", "default")
    paid = [
        call
        for call in manifest.get("calls", [])
        if policy == "tier2-only" or call.get("tier") in (2, 3)
    ]
    unit_impl = [
        call for call in paid if call.get("unit") == uid and call.get("role") in ("worker", "utility")
    ]
    task_impl = [call for call in paid if call.get("role") in ("worker", "utility")]
    reviews = [call for call in paid if call.get("role") in ("reviewer", "critic")]
    auxiliary = [call for call in paid if call.get("role") in ("explore", "utility")]
    if len(unit_impl) >= 3:
        return "paid implementation cap reached for this unit (3)"
    if len(task_impl) >= 6:
        return "paid implementation cap reached for this task (6)"
    if len(reviews) >= 12:
        return "paid review cap reached for this task (12)"
    if len(auxiliary) >= 6:
        return "paid auxiliary cap reached for this task (6)"
    return None


def check_launch(manifest: dict, uid: str, role: str) -> str | None:
    problem = check_budget(manifest)
    if problem:
        return problem
    if role in ("worker", "reviewer", "critic"):
        return paid_call_caps(manifest, uid)
    return None


def check_model_policy(manifest: dict, model: str | None) -> str | None:
    policy = (manifest.get("policy") or {}).get("name", "default")
    tier = tasklib.model_tier(model) if model else None
    if model and tier is None:
        return f"{model} is not in references/models.md"
    if policy == "tier2-only":
        if tier != 2:
            return f"{model} is tier {tier}; tier2-only requires tier 2"
        return None
    if tier in (2, 3) and not approved_tier(manifest, tier):
        return f"{model} is tier {tier} without a recorded owner approval"
    return None


def choose_implementer(manifest: dict, unit: dict) -> str | None:
    if unit.get("model"):
        return unit["model"]
    candidates = tasklib.reviewer_candidates(None, (manifest.get("policy") or {}).get("name", "default"))
    return candidates[0]["model"] if candidates else None


def unavailable_families(manifest: dict) -> list[str]:
    """Families whose model the provider rejected as unavailable in this task."""
    families: list[str] = []
    for call in manifest.get("calls", []):
        if "unavailable" not in str(call.get("error") or "").lower():
            continue
        family = tasklib.model_family(call.get("model"))
        if family and family not in families:
            families.append(family)
    return families


def choose_reviewer(manifest: dict, unit: dict, exclude: list[str]) -> dict | None:
    family = unit.get("implementer_family") or tasklib.model_family(unit.get("model"))
    candidates = tasklib.reviewer_candidates(
        family,
        (manifest.get("policy") or {}).get("name", "default"),
        exclude_families=list(dict.fromkeys(exclude + unavailable_families(manifest))),
    )
    for candidate in candidates:
        if candidate["model"] != unit.get("model"):
            return candidate
    return candidates[0] if candidates else None


def choose_critic(manifest: dict, unit: dict, exclude: list[str]) -> dict | None:
    """Pick an independent critic family, preferring one unused by reviewers.

    Under tier2-only risk units implementer plus two reviewers can exhaust the
    three-family pool, so a reviewer family is allowed as a documented fallback.
    """
    family = unit.get("implementer_family") or tasklib.model_family(unit.get("model"))
    policy = (manifest.get("policy") or {}).get("name", "default")
    base_exclude = list(dict.fromkeys(exclude + unavailable_families(manifest)))
    reviewer_families = tasklib.approved_review_families(unit)
    candidates = tasklib.reviewer_candidates(
        family,
        policy,
        exclude_families=list(dict.fromkeys(base_exclude + reviewer_families)),
    )
    if not candidates:
        candidates = tasklib.reviewer_candidates(family, policy, exclude_families=base_exclude)
    for candidate in candidates:
        if candidate["model"] != unit.get("model"):
            return candidate
    return candidates[0] if candidates else None


def git(cwd: Path | str, *args: str, timeout: int = 120) -> tuple[int, str, str]:
    return integrate.git(cwd, *args, timeout=timeout)


def default_worktree_builder(store: ManifestStore, task: str, uid: str) -> dict:
    manifest = store.load()
    unit = manifest["units"][uid]
    existing = unit.get("worktree")
    if existing and Path(existing).is_dir():
        return unit
    target = manifest.get("target") or {}
    repo = Path(str(target.get("repo") or "")).expanduser()
    if not repo.is_dir():
        raise PipelineError(f"target repo missing: {repo}")
    base = str(target.get("start_sha") or "")
    if not tasklib.SHA_RE.match(base):
        code, out, _err = git(repo, "rev-parse", str(target.get("ref")))
        if code != 0:
            raise PipelineError(f"cannot resolve base ref {target.get('ref')}")
        base = out
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    branch = unit.get("branch") or f"orch/{task}/{uid}-{stamp}"
    worktree = tasklib.task_dir(task) / "wt" / uid
    worktree.parent.mkdir(parents=True, exist_ok=True)
    code, out, err = git(repo, "worktree", "add", "-b", branch, str(worktree), base)
    if code != 0:
        raise PipelineError(f"cannot create worktree: {err or out}")

    def record(manifest_mut: dict) -> None:
        row = manifest_mut["units"][uid]
        row["worktree"] = str(worktree)
        row["branch"] = branch
        row["base_sha"] = base
        row["state"] = "ready"
        manifest_mut.setdefault("target", {}).setdefault("start_sha", base)

    store.update(record)
    return store.load()["units"][uid]


def default_brief_builder(task: str, uid: str, role: str, model: str | None, family: str | None) -> Path:
    text = brief.build(task, uid, role, model=model, implementer_family=family)
    path = tasklib.briefs_dir(task) / f"{uid}.{role}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def default_gate_runner(task: str, uid: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [sys.executable, str(SKILL_DIR / "gate.py"), "unit", "--task", task, "--unit", uid],
            text=True,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"gate failed to run: {error}"
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()[-4000:]


def default_integrator_factory(task: str, uid: str, store: ManifestStore):
    return integrate.Integrator(task, uid, store=store)


def default_owner_gate(task: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [sys.executable, str(SKILL_DIR / "gate.py"), "owner", "--task", task],
            text=True,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"owner gate failed to run: {error}"
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()[-4000:]


class Pipeline:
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

    # --------------------------------------------------------------------- launch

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
        excluded_families.extend(unavailable_families(manifest))
        candidates = tasklib.reviewer_candidates(
            None,
            (manifest.get("policy") or {}).get("name", "default"),
            exclude_families=list(dict.fromkeys(excluded_families)),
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
        next_model = tasklib.next_variant(current)
        if next_model and check_model_policy(manifest, next_model) is None:
            replacement = next_model
        else:
            family = unit.get("implementer_family") or tasklib.model_family(current)
            excluded = [family] if family else []
            excluded.extend(unavailable_families(manifest))
            candidates = [
                item
                for item in tasklib.reviewer_candidates(
                    None,
                    (manifest.get("policy") or {}).get("name", "default"),
                    exclude_families=list(dict.fromkeys(excluded)),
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
                            dict.fromkeys(tried_families + unavailable_families(manifest))
                        ),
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
                raise PipelineError("no independent reviewer family available")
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
                raise PipelineError("no independent critic family available")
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

    # ------------------------------------------------------------------ integration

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

    def drive_reviews(
        self,
        uid: str,
        *,
        report: dict | None = None,
        resumed: int = 0,
        switched: int = 0,
        rounds: int = 0,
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
        if report is not None:
            resumed, switched = self.fix_worker(uid, report, resumed, switched)
            fixed()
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
                if review["action"] == "fix":
                    exclude = review.get("exclude", exclude)
                    if rounds >= self.max_rounds:
                        break
                    resumed, switched = self.fix_worker(
                        uid, review["report"], resumed, switched
                    )
                    fixed()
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
                    resumed, switched = self.fix_worker(
                        uid, critique["report"], resumed, switched
                    )
                    fixed()
                    continue
            ok, output = self.gate_runner(self.task, uid)
            if not ok:
                raise PipelineError("G2 gate failed after review: " + output)
            return self.integrate(uid)
        raise PipelineError("review round cap reached")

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


def summary_lines(result: dict) -> list[str]:
    """Compact one-line-per-unit output for the orchestrator."""
    units = result.get("units")
    if isinstance(units, dict):
        head = f"{result.get('task')}: {'ok' if result.get('ok') else 'failed'}"
        if "merged" in result:
            head += f" merged={result['merged']}"
        if result.get("target"):
            head += f" target={str(result['target'])[:12]}"
        lines = [head]
        for uid in sorted(units):
            item = units[uid] or {}
            action = item.get("action") or "unknown"
            detail = ""
            if item.get("merge_sha"):
                detail = f" merge={str(item['merge_sha'])[:12]}"
            elif item.get("error"):
                detail = f": {item['error']}"
            lines.append(f"{uid} {action}{detail}")
        if result.get("owner_ok") is False:
            lines.append("owner: FAIL")
        return lines
    action = result.get("action") or ("ok" if result.get("ok") else "failed")
    detail = ""
    if result.get("merge_sha"):
        detail = f" merge={str(result['merge_sha'])[:12]}"
    elif result.get("error"):
        detail = f": {result['error']}"
    return [f"{result.get('unit') or result.get('task')}: {action}{detail}"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    unit = sub.add_parser("run-unit", help="drive one unit to merged or a stopped state")
    unit.add_argument("--task", required=True)
    unit.add_argument("--unit", required=True)
    unit.add_argument("--resume", action="store_true")
    unit.add_argument("--cleanup", action="store_true", help="trash the worktree after merge when approved")
    unit.add_argument("--summary", action="store_true", help="compact one-line-per-unit output")
    unit.add_argument("--json", action="store_true")
    task = sub.add_parser("run-task", help="drive every ready unit in waves")
    task.add_argument("--task", required=True)
    task.add_argument("--max-concurrency", type=int, default=4)
    task.add_argument("--resume", action="store_true")
    task.add_argument("--cleanup", action="store_true", help="trash merged worktrees when approved")
    task.add_argument("--summary", action="store_true", help="compact one-line-per-unit output")
    task.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pipeline = Pipeline(args.task, cleanup=getattr(args, "cleanup", False))
    try:
        if args.command == "run-unit":
            pipeline.acquire()
            try:
                result = pipeline.run_unit(args.unit, resume=args.resume)
            finally:
                pipeline.release()
        else:
            result = pipeline.run_task(args.max_concurrency, resume=args.resume)
    except (PipelineError, agentapi.ApiError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.summary:
        for line in summary_lines(result):
            print(line)
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        action = result.get("action") or ("ok" if result.get("ok") else "failed")
        print(f"{args.task}: {action}")
        if result.get("error"):
            print(result["error"])
    return 0 if result.get("action") in ("merged", "passed", "noop") or result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
