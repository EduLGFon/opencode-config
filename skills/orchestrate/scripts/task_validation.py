#!/usr/bin/env python3
"""Manifest and structured report validation."""

from __future__ import annotations

import roles
from task_base import (
    CRITIC_MODES,
    EFFORT_MINUTES,
    POLICIES,
    REPORT_STATUSES,
    RISK_REVIEWS,
    ROLES,
    SCHEMA_VERSION,
    SEVERITIES,
    SHA_RE,
    SLUG_RE,
    STATES,
    TERMINAL_STATES,
)
from task_models import model_tier
from task_verdicts import approved_critic_families

def path_overlap(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        value = value.strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        return value.rstrip("/")

    left, right = norm(left), norm(right)
    wildcard = min(
        [i for i in (left.find("*"), left.find("?"), left.find("[")) if i >= 0],
        default=len(left),
    )
    left_prefix = left[:wildcard].rstrip("/")
    wildcard = min(
        [i for i in (right.find("*"), right.find("?"), right.find("[")) if i >= 0],
        default=len(right),
    )
    right_prefix = right[:wildcard].rstrip("/")
    if left == right:
        return True
    return (
        left.startswith(right + "/")
        or right.startswith(left + "/")
        or (left_prefix and right_prefix and (
            left_prefix == right_prefix
            or left_prefix.startswith(right_prefix + "/")
            or right_prefix.startswith(left_prefix + "/")
        ))
    )


def _cycles(units: dict) -> list[list[str]]:
    found: list[list[str]] = []
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(uid: str) -> None:
        state[uid] = 1
        stack.append(uid)
        for dep in units[uid].get("depends_on", []):
            if state.get(dep) == 1:
                start = stack.index(dep)
                found.append(stack[start:] + [dep])
            elif state.get(dep, 0) == 0 and dep in units:
                visit(dep)
        stack.pop()
        state[uid] = 2

    for uid in units:
        if state.get(uid, 0) == 0:
            visit(uid)
    return found


def validate_manifest(manifest: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    if manifest.get("version") not in (1, SCHEMA_VERSION):
        errors.append(f"version must be 1 or {SCHEMA_VERSION}")
    if not SLUG_RE.match(str(manifest.get("task", ""))):
        errors.append("task slug is invalid")
    policy_obj = manifest.get("policy") if isinstance(manifest.get("policy"), dict) else {}
    policy = policy_obj.get("name")
    if policy not in POLICIES:
        errors.append(f"policy.name must be one of {sorted(POLICIES)}")
    critic = policy_obj.get("critic", "off" if manifest.get("version") == 1 else "advisory")
    if critic not in CRITIC_MODES:
        errors.append(f"policy.critic must be one of {sorted(CRITIC_MODES)}")
    quest = manifest.get("quest")
    if quest is not None and not isinstance(quest, dict):
        errors.append("quest must be an object when present")
    if critic == "required":
        quest_data = quest if isinstance(quest, dict) else {}
        if not str(quest_data.get("spec") or "").strip():
            warnings.append(
                "policy.critic is required without a recorded quest spec; critic intent fit is limited"
            )
    target = manifest.get("target", {})
    if not target.get("repo") or not target.get("ref"):
        errors.append("target.repo and target.ref are required")
    start_sha = target.get("start_sha")
    if start_sha and not SHA_RE.match(str(start_sha)):
        errors.append("target.start_sha is not a SHA")

    units = manifest.get("units")
    if not isinstance(units, dict) or not units:
        errors.append("units must be a non-empty object")
        units = {}

    for uid, unit in units.items():
        prefix = f"unit {uid}"
        if unit.get("id") != uid:
            errors.append(f"{prefix}: id does not match its key")
        if not unit.get("objective"):
            errors.append(f"{prefix}: objective is required")
        if unit.get("state") not in STATES:
            errors.append(f"{prefix}: invalid state {unit.get('state')!r}")
        if unit.get("effort") not in EFFORT_MINUTES:
            errors.append(f"{prefix}: invalid effort {unit.get('effort')!r}")
        if unit.get("risk") not in RISK_REVIEWS:
            errors.append(f"{prefix}: invalid risk {unit.get('risk')!r}")
        if not isinstance(unit.get("owned_paths"), list) or not unit.get("owned_paths"):
            errors.append(f"{prefix}: owned_paths must be a non-empty list")
        for key in ("reviewer_sessions", "critic_sessions", "pipeline_sessions", "verdicts"):
            if unit.get(key) is not None and not isinstance(unit.get(key), list):
                errors.append(f"{prefix}: {key} must be a list")
        if "reviewer_verdicts" in unit and not isinstance(unit.get("reviewer_verdicts"), list):
            errors.append(f"{prefix}: reviewer_verdicts must be a list")
        for dep in unit.get("depends_on", []):
            if dep == uid:
                errors.append(f"{prefix}: depends on itself")
            elif dep not in units:
                errors.append(f"{prefix}: unknown dependency {dep!r}")
        if unit.get("state") == "merged":
            if not unit.get("merge_sha") or not SHA_RE.match(str(unit["merge_sha"])):
                errors.append(f"{prefix}: merged unit needs merge_sha")
            if not unit.get("reviewed_sha"):
                errors.append(f"{prefix}: merged unit needs reviewed_sha")
            if critic == "required" and not approved_critic_families(unit):
                errors.append(f"{prefix}: merged unit needs an independent critic PASS")
        if policy == "tier2-only":
            value = unit.get("model")
            if value and model_tier(value) not in (None, 2):
                errors.append(
                    f"{prefix}: model {value!r} is tier {model_tier(value)}, policy is tier2-only"
                )
        elif policy == "default":
            value = unit.get("model")
            tier = model_tier(value) if value else None
            if tier in (2, 3):
                scope_need = f"tier {tier}"
                if not any(scope_need in str(a.get("scope", "")).lower() for a in manifest.get("approvals", [])):
                    warnings.append(
                        f"{prefix}: model {value!r} is tier {tier} without a recorded {scope_need} approval"
                    )

    ids = list(units)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            if units[left].get("state") in TERMINAL_STATES or units[right].get("state") in TERMINAL_STATES:
                continue
            for lpath in units[left].get("owned_paths", []):
                for rpath in units[right].get("owned_paths", []):
                    if path_overlap(lpath, rpath):
                        errors.append(
                            f"owned path overlap: {left}:{lpath} and {right}:{rpath}"
                        )

    for cycle in _cycles(units):
        errors.append("dependency cycle: " + " -> ".join(cycle))

    calls = manifest.get("calls", [])
    if not isinstance(calls, list):
        errors.append("calls must be a list")
        calls = []
    for index, call in enumerate(calls):
        prefix = f"call {index}"
        if call.get("unit") and call.get("unit") not in units:
            errors.append(f"{prefix}: unknown unit {call.get('unit')!r}")
        if call.get("role") not in ROLES:
            errors.append(f"{prefix}: invalid role {call.get('role')!r}")
        tier = call.get("tier")
        if not isinstance(tier, int) or tier not in (0, 1, 2, 3):
            errors.append(f"{prefix}: tier must be 0-3")
        elif policy == "tier2-only" and tier != 2:
            errors.append(f"{prefix}: tier {tier} violates tier2-only")
        if tier in (2, 3):
            scope_need = f"tier {tier}"
            if not any(scope_need in str(a.get("scope", "")).lower() for a in manifest.get("approvals", [])):
                if policy == "tier2-only" and tier == 2:
                    pass
                else:
                    warnings.append(f"{prefix}: tier {tier} call without a recorded {scope_need} approval")

    budget = manifest.get("budget", {})
    limit = budget.get("limit_usd")
    spent = budget.get("spent_usd", 0.0)
    if not isinstance(spent, (int, float)) or spent < 0:
        errors.append("budget.spent_usd must be >= 0")
    if limit is not None and spent > float(limit) + 1e-9:
        errors.append(f"budget exceeded: spent {spent:.6f} > limit {limit}")

    return errors, warnings


def validate_report(report: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, dict):
        return ["report must be a JSON object"]
    if report.get("version") != 1:
        errors.append("version must be 1")
    role = report.get("role")
    if role not in ROLES:
        return errors + [f"role must be one of {sorted(ROLES)}"]
    spec = roles.ROLE_SPECS[role]
    if not report.get("unit"):
        errors.append("unit is required")
    if report.get("status") not in REPORT_STATUSES[role]:
        errors.append(f"status for {role} must be one of {sorted(REPORT_STATUSES[role])}")
    sha = report.get("sha")
    if sha is not None and not SHA_RE.match(str(sha)):
        errors.append("sha must be null or 7-40 lowercase hex characters")
    if "files" not in report:
        errors.append("files is required")
    for key in ("files", "commands", "acceptance", "findings"):
        if key in report and not isinstance(report[key], list):
            errors.append(f"{key} must be a list")
    if spec.findings_required and "findings" not in report:
        errors.append(f"{role} reports need a findings list")
    for command in report.get("commands", []):
        if not isinstance(command, dict) or not command.get("cmd"):
            errors.append("each command needs a cmd")
        elif not isinstance(command.get("exit"), int):
            errors.append(f"command has no integer exit: {command.get('cmd')!r}")
    for item in report.get("acceptance", []):
        if not isinstance(item, dict) or not item.get("criterion"):
            errors.append("each acceptance item needs a criterion")
        elif not isinstance(item.get("pass"), bool):
            errors.append(f"acceptance item has no boolean pass: {item.get('criterion')!r}")
        elif item.get("method") is not None and item.get("method") not in ("test", "manual", "command"):
            errors.append(
                f"acceptance item method must be test, manual or command: {item.get('method')!r}"
            )
    findings = report.get("findings", [])
    for finding in findings if isinstance(findings, list) else []:
        if not isinstance(finding, dict):
            errors.append("each finding must be an object")
            continue
        if finding.get("severity") not in SEVERITIES:
            errors.append(f"invalid finding severity: {finding.get('severity')!r}")
        if not finding.get("message"):
            errors.append("each finding needs a message")
        category = finding.get("category")
        if category is not None and not isinstance(category, str):
            errors.append("finding category must be a string")
    usage = report.get("usage", {})
    if usage and not isinstance(usage, dict):
        errors.append("usage must be an object")
    elif isinstance(usage, dict):
        for key in ("tokens_in", "tokens_out", "tokens_reasoning", "cache_read"):
            if not isinstance(usage.get(key, 0), int) or usage.get(key, 0) < 0:
                errors.append(f"usage.{key} must be a non-negative integer")
    if spec.family_required and not report.get("family"):
        errors.append(f"{role} reports need a family")
    if spec.commands_required and not report.get("commands"):
        errors.append(f"{role} reports need at least one command")
    if spec.acceptance_required and not report.get("acceptance"):
        errors.append(f"{role} reports need acceptance evidence")
    if role in ("worker", "utility") and report.get("status") == "DONE":
        if any(command.get("exit") != 0 for command in report.get("commands", [])):
            errors.append("DONE requires every command to exit 0")
        if not all(item.get("pass") for item in report.get("acceptance", [])):
            errors.append("DONE requires every acceptance item to pass")
    blocking = [
        finding
        for finding in (findings if isinstance(findings, list) else [])
        if isinstance(finding, dict)
        and finding.get("severity") in roles.BLOCKING_SEVERITIES
    ]
    if spec.family == "verdict":
        if report.get("status") in ("PASS", "FAIL") and not sha:
            errors.append(f"{role} PASS/FAIL reports need the reviewed SHA")
        if report.get("status") == "PASS" and blocking:
            errors.append("PASS cannot carry blocker or major findings")
        if spec.fail_requires_blocking_finding and report.get("status") == "FAIL" and not blocking:
            errors.append(f"{role} FAIL needs at least one blocker or major finding")
    return errors
