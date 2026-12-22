#!/usr/bin/env python3
"""Report validation, ingestion and model-call accounting."""

from __future__ import annotations

import json

from rate_limits import record_shared_rate_limit
from task_base import RATE_RE, ROLES, SEVERITIES, VERDICT_ROLES, now
from task_models import cost_usd, model_family, model_tier
from task_storage import (
    append_event,
    ensure_dirs,
    load,
    reports_dir,
    root_dir,
    save,
    task_dir,
)
from task_validation import validate_report
from task_verdicts import (
    approved_critic_families,
    approved_review_families,
    critic_mode,
    required_reviews,
)

def add_call(
    manifest: dict,
    unit: str | None,
    role: str,
    model: str | None,
    tier: int,
    outcome: str,
    session: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_reasoning: int = 0,
    cache_read: int = 0,
    error: str | None = None,
) -> dict:
    if role not in ROLES:
        raise ValueError(f"invalid role: {role!r}")
    if tier not in (0, 1, 2, 3):
        raise ValueError("tier must be 0-3")
    if manifest.get("policy", {}).get("name") == "tier2-only" and tier != 2:
        raise ValueError("tier2-only policy permits tier 2 calls only")
    if unit and unit not in manifest.get("units", {}):
        raise ValueError(f"unknown unit: {unit!r}")
    call = {
        "at": now(),
        "unit": unit,
        "role": role,
        "model": model,
        "tier": tier,
        "session": session,
        "outcome": outcome,
        "tokens_in": max(0, int(tokens_in)),
        "tokens_out": max(0, int(tokens_out)),
        "tokens_reasoning": max(0, int(tokens_reasoning)),
        "cache_read": max(0, int(cache_read)),
        "cost_usd": cost_usd(model, max(0, int(tokens_in)), max(0, int(tokens_out))),
        "error": error,
    }
    manifest.setdefault("calls", []).append(call)
    if error and RATE_RE.search(str(error)):
        record_shared_rate_limit(root_dir(), model, model_family(model), str(error))
    manifest.setdefault("budget", {})["spent_usd"] = round(
        float(manifest.get("budget", {}).get("spent_usd", 0.0)) + call["cost_usd"], 6
    )
    return call


def ingest_report(slug: str, report: dict, source: str | None = None) -> dict:
    errors = validate_report(report)
    if errors:
        raise ValueError("invalid report:\n- " + "\n- ".join(errors))
    manifest = load(slug)
    unit_id = report["unit"]
    unit = manifest.get("units", {}).get(unit_id)
    if unit is None:
        raise ValueError(f"unknown unit: {unit_id!r}")

    ensure_dirs(slug)
    stamp = now().replace(":", "").replace("-", "")
    sequence = len(unit.get("reports", [])) + 1
    filename = f"{unit_id}-{report['role']}-{stamp}-{sequence:02d}.json"
    path = reports_dir(slug) / filename
    path.write_text(json.dumps(report, indent=2) + "\n")
    unit.setdefault("reports", []).append(str(path.relative_to(task_dir(slug))))
    if source:
        report = {**report, "source": source}

    model = report.get("model") or unit.get("model")
    tier = report.get("tier")
    if tier is None:
        tier = model_tier(model) if model else 0
    add_call(
        manifest,
        unit_id,
        report["role"],
        model,
        int(tier),
        report["status"],
        session=report.get("session"),
        tokens_in=report.get("usage", {}).get("tokens_in", 0),
        tokens_out=report.get("usage", {}).get("tokens_out", 0),
        tokens_reasoning=report.get("usage", {}).get("tokens_reasoning", 0),
        cache_read=report.get("usage", {}).get("cache_read", 0),
        error=report.get("error"),
    )

    status = report["status"]
    if report["role"] in ("worker", "utility"):
        unit["attempts"] = int(unit.get("attempts", 0)) + 1
        unit["ended_at"] = now()
        unit["note"] = report.get("notes", "") or unit.get("note", "")
        if status == "DONE":
            unit["worker_sha"] = report.get("sha")
            unit["state"] = "review_ready"
        elif status == "BLOCKED":
            unit["state"] = "blocked"
        elif status == "NO-OP":
            unit["state"] = "noop"
    elif report["role"] == "explore":
        unit["attempts"] = int(unit.get("attempts", 0)) + 1
        unit["ended_at"] = now()
        unit["note"] = report.get("notes", "") or unit.get("note", "")
        if status == "DONE":
            unit["worker_sha"] = report.get("sha")
            unit["state"] = "review_ready" if report.get("files") else "noop"
        elif status == "BLOCKED":
            unit["state"] = "blocked"
        else:
            unit["state"] = "noop"
    elif report["role"] in VERDICT_ROLES:
        stored_findings: list[dict] = []
        raw_findings = report.get("findings")
        if isinstance(raw_findings, list):
            for finding in raw_findings:
                if not isinstance(finding, dict):
                    continue
                stored_findings.append(
                    {
                        "severity": finding.get("severity"),
                        "category": finding.get("category"),
                        "file": finding.get("file"),
                        "line": finding.get("line"),
                        "message": str(finding.get("message") or "")[:300],
                    }
                )
        finding_counts = {severity: 0 for severity in sorted(SEVERITIES)}
        for finding in stored_findings:
            severity = finding.get("severity")
            if severity in finding_counts:
                finding_counts[severity] += 1
        verdict = {
            "at": now(),
            "role": report["role"],
            "verdict": status,
            "family": report.get("family"),
            "sha": report.get("sha"),
            "model": model,
            "findings": stored_findings,
            "finding_counts": finding_counts,
            "notes": report.get("notes", ""),
        }
        unit.setdefault("verdicts", []).append(verdict)
        if report["role"] == "reviewer":
            if status == "PASS":
                needed = required_reviews(unit)
                if len(approved_review_families(unit)) >= needed and unit.get("worker_sha"):
                    unit["reviewed_sha"] = unit["worker_sha"]
                    if critic_mode(manifest) in ("required", "advisory") and not approved_critic_families(unit):
                        unit["state"] = "critiquing"
                    else:
                        unit["state"] = "passed"
                else:
                    unit["state"] = "reviewing"
            elif status == "FAIL":
                unit["state"] = "changes_requested"
            else:
                note = f"reviewer blocked: {report.get('notes', '')}".strip()
                unit["note"] = (unit.get("note", "") + " | " + note).strip(" |")
        else:
            if status == "PASS":
                if len(approved_review_families(unit)) >= required_reviews(unit) and unit.get("worker_sha"):
                    unit["reviewed_sha"] = unit["reviewed_sha"] or unit["worker_sha"]
                    if critic_mode(manifest) in ("required", "advisory") and not approved_critic_families(unit):
                        unit["state"] = "critiquing"
                    else:
                        unit["state"] = "passed"
                else:
                    unit["state"] = "reviewing"
            elif status == "FAIL":
                if critic_mode(manifest) == "required":
                    unit["state"] = "changes_requested"
                else:
                    for finding in report.get("findings", []):
                        if not isinstance(finding, dict):
                            continue
                        if finding.get("severity") in ("blocker", "major"):
                            unit.setdefault("follow_ups", []).append(
                                f"critic advisory: {finding.get('message', '')}"
                            )
                    if len(approved_review_families(unit)) >= required_reviews(unit) and unit.get("worker_sha"):
                        unit["reviewed_sha"] = unit["reviewed_sha"] or unit["worker_sha"]
                        unit["state"] = "passed"
            else:
                note = f"critic blocked: {report.get('notes', '')}".strip()
                unit["note"] = (unit.get("note", "") + " | " + note).strip(" |")

    append_event(
        slug,
        {
            "type": "report",
            "unit": unit_id,
            "role": report["role"],
            "status": status,
            "path": str(path),
        },
    )
    save(slug, manifest)
    return {"path": str(path), "state": unit["state"]}


def latest_reports(slug: str, unit: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for relative in unit.get("reports", []):
        path = task_dir(slug) / relative
        if not path.exists():
            continue
        report = json.loads(path.read_text())
        result[report.get("role", "")] = report
    return result
