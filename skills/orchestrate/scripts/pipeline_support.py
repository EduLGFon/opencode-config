#!/usr/bin/env python3
"""Pipeline constants, report helpers, policy checks and default adapters."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import brief
import integrate
import tasklib
from rate_limits import shared_cooling_families

SKILL_DIR = Path(__file__).resolve().parent
JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)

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


def collected_blocking_findings(task: str, unit: dict, report: dict) -> list[dict]:
    """Blocking findings from all failed review rounds on the current SHA."""
    sha = str(report.get("sha") or unit.get("worker_sha") or "")
    seen: set[tuple] = set()
    collected: list[dict] = []

    def add(finding: dict) -> None:
        key = (
            finding.get("severity"),
            finding.get("file"),
            finding.get("line"),
            finding.get("message"),
        )
        if key not in seen:
            seen.add(key)
            collected.append(finding)

    for relative in unit.get("reports") or []:
        path = tasklib.task_dir(task) / str(relative)
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("role") not in ("reviewer", "critic") or data.get("status") != "FAIL":
            continue
        if sha and data.get("sha") not in (None, sha):
            continue
        for finding in blocking_findings(data):
            add(finding)
    for finding in blocking_findings(report):
        add(finding)
    return collected


def blocking_finding_keys(report: dict) -> list[str]:
    keys: list[str] = []
    for finding in blocking_findings(report):
        message = " ".join(str(finding.get("message") or "").lower().split())[:160]
        keys.append(
            f"{finding.get('file') or ''}:{finding.get('line') or 0}:{message}"
        )
    return sorted(set(keys))


def fix_prompt(
    report: dict,
    *,
    findings: list[dict] | None = None,
    acceptance: list[str] | None = None,
    report_path: str | None = None,
) -> str:
    items = blocking_findings(report) if findings is None else findings
    commands = failing_commands(report)
    lines = [
        "The review failed. Fix only these findings in this worktree, keep the",
        "owned paths and contracts unchanged, rerun the acceptance checks, commit,",
        "and reply with the structured JSON report.",
        "",
    ]
    if report_path:
        lines.extend((f"Review report: {report_path}", ""))
    if items:
        lines.append("Findings:")
        for finding in items[:20]:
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
    if acceptance:
        lines.append("")
        lines.append("Acceptance commands (rerun before DONE):")
        lines.extend(f"- {item}" for item in acceptance)
    lines.extend(
        (
            "",
            "If a finding is incorrect, do not silently ignore it: report BLOCKED with",
            "file:line counter-evidence.",
            "Commit the fix and report DONE only with a new HEAD SHA and a clean",
            "`git status --porcelain`.",
        )
    )
    return "\n".join(lines)


def worker_contract_prompt(problems: list[str], acceptance: list[str] | None = None) -> str:
    lines = [
        "Your DONE report violated the mechanical worker contract:",
        *[f"- {problem}" for problem in problems],
        "",
        "Fix only the repository and commit state for the current objective; do not expand scope.",
        "Commit all intended files in the worktree, ensure `git status --porcelain` is empty,",
        "and report DONE with the new HEAD SHA in the structured JSON report.",
        "If the previous fix produced no changes, report BLOCKED with evidence instead of",
        "claiming DONE.",
    ]
    if acceptance:
        lines.append("")
        lines.append("Acceptance commands (rerun before DONE):")
        lines.extend(f"- {item}" for item in acceptance)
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


def cooling_families(manifest: dict, at: datetime | None = None) -> list[str]:
    """Families cooling down in this task or the shared account ledger."""
    families: list[str] = []
    for row in tasklib.rate_cooldowns(manifest, at=at):
        if not row.get("cooling"):
            continue
        family = tasklib.model_family(row.get("model"))
        if family and family not in families:
            families.append(family)
    for family in shared_cooling_families(tasklib.ROOT, at=at):
        if family not in families:
            families.append(family)
    return families


def choose_implementer(manifest: dict, unit: dict) -> str | None:
    policy = (manifest.get("policy") or {}).get("name", "default")
    excluded = list(dict.fromkeys(cooling_families(manifest) + unavailable_families(manifest)))
    if unit.get("model"):
        model = unit["model"]
        family = tasklib.model_family(model)
        if family not in excluded:
            return model
        candidates = tasklib.reviewer_candidates(
            None, policy, exclude_families=excluded, role="worker"
        )
        for candidate in candidates:
            if candidate["model"] != model:
                return candidate["model"]
        return None
    candidates = tasklib.reviewer_candidates(
        None, policy, exclude_families=excluded, role="worker"
    )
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
        exclude_families=list(
            dict.fromkeys(exclude + cooling_families(manifest) + unavailable_families(manifest))
        ),
        role="reviewer",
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
    base_exclude = list(
        dict.fromkeys(exclude + cooling_families(manifest) + unavailable_families(manifest))
    )
    reviewer_families = tasklib.approved_review_families(unit)
    candidates = tasklib.reviewer_candidates(
        family,
        policy,
        exclude_families=list(dict.fromkeys(base_exclude + reviewer_families)),
        role="critic",
    )
    if not candidates:
        candidates = tasklib.reviewer_candidates(
            family, policy, exclude_families=base_exclude, role="critic"
        )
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
