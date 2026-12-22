#!/usr/bin/env python3
"""Task usage, status, owner report and markdown rendering."""

from __future__ import annotations

import difflib
import re
from datetime import datetime, timedelta, timezone

from task_base import (
    ACTIVE_STATES,
    EFFORT_MINUTES,
    RATE_RE,
    ROLES,
    TERMINAL_STATES,
    minutes_since,
    parse_time,
)
from task_verdicts import (
    approved_critic_families,
    approved_review_families,
    critic_mode,
    required_reviews,
    unit_verdicts,
)

def usage_summary(manifest: dict) -> dict:
    """Aggregate real token and cost usage from recorded calls."""
    units: dict[str, dict[str, dict]] = {}
    models: dict[str, dict] = {}
    totals = {
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_reasoning": 0,
        "cache_read": 0,
        "cost_usd": 0.0,
    }
    for call in manifest.get("calls", []):
        tokens_in = int(call.get("tokens_in") or 0)
        tokens_out = int(call.get("tokens_out") or 0)
        reasoning = int(call.get("tokens_reasoning") or 0)
        cache_read = int(call.get("cache_read") or 0)
        cost = float(call.get("cost_usd") or 0.0)
        totals["calls"] += 1
        totals["tokens_in"] += tokens_in
        totals["tokens_out"] += tokens_out
        totals["tokens_reasoning"] += reasoning
        totals["cache_read"] += cache_read
        totals["cost_usd"] += cost
        unit = call.get("unit") or "(task)"
        role = call.get("role") or "unknown"
        row = units.setdefault(unit, {}).setdefault(
            role,
            {
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_reasoning": 0,
                "cache_read": 0,
                "cost_usd": 0.0,
            },
        )
        row["calls"] += 1
        row["tokens_in"] += tokens_in
        row["tokens_out"] += tokens_out
        row["tokens_reasoning"] += reasoning
        row["cache_read"] += cache_read
        row["cost_usd"] += cost
        model = call.get("model") or "unknown"
        model_row = models.setdefault(
            model,
            {
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_reasoning": 0,
                "cache_read": 0,
                "cost_usd": 0.0,
            },
        )
        model_row["calls"] += 1
        model_row["tokens_in"] += tokens_in
        model_row["tokens_out"] += tokens_out
        model_row["tokens_reasoning"] += reasoning
        model_row["cache_read"] += cache_read
        model_row["cost_usd"] += cost
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    for roles in units.values():
        for entry in roles.values():
            entry["cost_usd"] = round(entry["cost_usd"], 6)
    for row in models.values():
        row["cost_usd"] = round(row["cost_usd"], 6)
    return {
        "task": manifest.get("task"),
        "totals": totals,
        "units": [
            {"unit": unit, "roles": roles}
            for unit, roles in sorted(
                units.items(), key=lambda item: -sum(row["tokens_in"] for row in item[1].values())
            )
        ],
        "models": sorted(
            ({"model": model, **row} for model, row in models.items()),
            key=lambda row: -row["tokens_in"],
        ),
    }


def format_usage(data: dict) -> str:
    totals = data["totals"]
    lines = [
        f"Task: {data.get('task')}  calls: {totals['calls']}  "
        f"tokens in/out: {totals['tokens_in']}/{totals['tokens_out']}  "
        f"reasoning: {totals['tokens_reasoning']}  cache read: {totals['cache_read']}  "
        f"cost: {totals['cost_usd']:.4f}"
    ]
    for unit in data.get("units", []):
        for role, row in sorted(unit["roles"].items()):
            lines.append(
                f"{unit['unit']:<10} {role:<9} calls={row['calls']:<4} "
                f"in={row['tokens_in']:<9} out={row['tokens_out']:<8} "
                f"reason={row['tokens_reasoning']:<8} cache={row['cache_read']:<10} "
                f"cost={row['cost_usd']:.4f}"
            )
    return "\n".join(lines)


def _critic_cell(mode: str, unit: dict) -> str:
    if mode == "required":
        return f"{len(approved_critic_families(unit))}/1"
    if mode == "advisory":
        verdicts = unit_verdicts(unit, "critic")
        if not verdicts:
            return "adv:-"
        return f"adv:{verdicts[-1].get('verdict', '?')}"
    return "off"


def _normalize_finding_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _finding_duplicate(finding: dict, others: list[dict]) -> bool:
    message = _normalize_finding_text(str(finding.get("message") or ""))
    if not message:
        return False
    file_value = str(finding.get("file") or "")
    for other in others:
        other_message = _normalize_finding_text(str(other.get("message") or ""))
        if not other_message:
            continue
        if message == other_message:
            return True
        if file_value and str(other.get("file") or "") == file_value:
            if message in other_message or other_message in message:
                return True
            if difflib.SequenceMatcher(None, message, other_message).ratio() >= 0.6:
                return True
    return False


def _metric_row() -> dict:
    return {
        "calls": 0,
        "outcomes": {},
        "verdicts": 0,
        "pass": 0,
        "fail": 0,
        "blocked": 0,
        "findings": {severity: 0 for severity in ("blocker", "major", "minor", "nit")},
        "categories": {},
        "novel_findings": 0,
        "duplicate_findings": 0,
    }


def _bump_outcome(row: dict, outcome: str) -> None:
    row["outcomes"][outcome] = row["outcomes"].get(outcome, 0) + 1


def _bump_verdict(row: dict, state: str) -> None:
    row["verdicts"] += 1
    if state in ("pass", "fail", "blocked"):
        row[state] += 1


def _bump_finding(row: dict, finding: dict) -> None:
    severity = str(finding.get("severity") or "")
    if severity in row["findings"]:
        row["findings"][severity] += 1
    category = str(finding.get("category") or "uncategorized")
    row["categories"][category] = row["categories"].get(category, 0) + 1


def _merge_metric_rows(target: dict, source: dict) -> None:
    for key, value in source.items():
        if isinstance(value, dict):
            dest = target.setdefault(key, {})
            for item, count in value.items():
                dest[item] = dest.get(item, 0) + count
        else:
            target[key] = target.get(key, 0) + value


def role_metrics(manifest: dict) -> dict:
    roles = {role: _metric_row() for role in sorted(ROLES)}
    models: dict[str, dict[str, dict]] = {}
    for call in manifest.get("calls", []):
        role = call.get("role")
        if role not in roles:
            continue
        outcome = str(call.get("outcome") or "unknown")
        roles[role]["calls"] += 1
        _bump_outcome(roles[role], outcome)
        model = str(call.get("model") or "unknown")
        row = models.setdefault(role, {}).setdefault(model, _metric_row())
        row["calls"] += 1
        _bump_outcome(row, outcome)
    unit_rows: dict[str, dict] = {}
    for uid, unit in (manifest.get("units") or {}).items():
        row = {"verdicts": {}, "first_pass_round": {}}
        for role in ("reviewer", "critic"):
            verdicts = unit_verdicts(unit, role)
            row["verdicts"][role] = len(verdicts)
            first_pass = None
            for index, verdict in enumerate(verdicts, start=1):
                state = str(verdict.get("verdict") or "").lower()
                model = str(verdict.get("model") or "unknown")
                role_row = roles[role]
                model_row = models.setdefault(role, {}).setdefault(model, _metric_row())
                _bump_verdict(role_row, state)
                _bump_verdict(model_row, state)
                if first_pass is None and state == "pass":
                    first_pass = index
                for finding in verdict.get("findings") or []:
                    if not isinstance(finding, dict):
                        continue
                    _bump_finding(role_row, finding)
                    _bump_finding(model_row, finding)
            row["first_pass_round"][role] = first_pass
            if role == "critic":
                reviewers_by_sha: dict[str, list[dict]] = {}
                for verdict in unit_verdicts(unit, "reviewer"):
                    sha = str(verdict.get("sha") or "")
                    reviewers_by_sha.setdefault(sha, []).extend(
                        finding
                        for finding in verdict.get("findings") or []
                        if isinstance(finding, dict)
                    )
                for verdict in verdicts:
                    reviewer_findings = reviewers_by_sha.get(str(verdict.get("sha") or ""), [])
                    model = str(verdict.get("model") or "unknown")
                    model_row = models.setdefault(role, {}).setdefault(model, _metric_row())
                    for finding in verdict.get("findings") or []:
                        if not isinstance(finding, dict):
                            continue
                        key = (
                            "duplicate_findings"
                            if _finding_duplicate(finding, reviewer_findings)
                            else "novel_findings"
                        )
                        roles["critic"][key] += 1
                        model_row[key] += 1
        unit_rows[uid] = row
    return {"roles": roles, "models": models, "units": unit_rows}


def aggregate_role_metrics(manifests: list[dict]) -> dict:
    roles = {role: _metric_row() for role in sorted(ROLES)}
    models: dict[str, dict[str, dict]] = {}
    units: list[dict] = []
    for manifest in manifests:
        data = role_metrics(manifest)
        for role, row in data["roles"].items():
            _merge_metric_rows(roles[role], row)
        for role, per_model in data["models"].items():
            for model, row in per_model.items():
                target = models.setdefault(role, {}).setdefault(model, _metric_row())
                _merge_metric_rows(target, row)
        units.append({"task": manifest.get("task"), "units": data["units"]})
    return {"tasks": len(manifests), "roles": roles, "models": models, "units": units}


def format_role_metrics(data: dict) -> str:
    lines = [f"Tasks: {data.get('tasks', 1)}"]
    for role, row in data.get("roles", {}).items():
        if not row["calls"] and not row["verdicts"]:
            continue
        lines.append(
            f"{role:<9} calls={row['calls']} outcomes={row['outcomes']} "
            f"verdicts={row['verdicts']} pass={row['pass']} fail={row['fail']} "
            f"findings={row['findings']} novel={row['novel_findings']} "
            f"duplicate={row['duplicate_findings']}"
        )
    for role, per_model in data.get("models", {}).items():
        for model, row in sorted(per_model.items()):
            if not row["calls"] and not row["verdicts"]:
                continue
            lines.append(
                f"  {role:<9} {model} calls={row['calls']} verdicts={row['verdicts']} "
                f"pass={row['pass']} fail={row['fail']} findings={row['findings']} "
                f"novel={row['novel_findings']} duplicate={row['duplicate_findings']}"
            )
    return "\n".join(lines)

def status(manifest: dict, at: datetime | None = None, rate_window_min: int = 30) -> dict:
    at = at or datetime.now(timezone.utc)
    rows = []
    attention = []
    critic_mode_name = critic_mode(manifest)
    for uid, unit in manifest.get("units", {}).items():
        elapsed = (
            minutes_since(unit.get("started_at"), at)
            if unit.get("state") in ACTIVE_STATES
            else None
        )
        bound = EFFORT_MINUTES.get(unit.get("effort", "medium"), 30)
        overdue = elapsed is not None and elapsed > bound
        stalled = elapsed is not None and elapsed > bound * 1.5
        row = {
            "id": uid,
            "state": unit.get("state"),
            "effort": unit.get("effort"),
            "risk": unit.get("risk"),
            "model": unit.get("model"),
            "attempts": unit.get("attempts", 0),
            "elapsed_min": round(elapsed, 1) if elapsed is not None else None,
            "bound_min": bound,
            "overdue": overdue,
            "stalled": stalled,
            "reviews": f"{len(approved_review_families(unit))}/{required_reviews(unit)}",
            "critic": _critic_cell(critic_mode_name, unit),
            "note": unit.get("note", ""),
        }
        rows.append(row)
        if stalled:
            attention.append(f"{uid}: stalled ({elapsed:.0f}m > {bound * 1.5:.0f}m)")
        elif overdue:
            attention.append(f"{uid}: overdue ({elapsed:.0f}m > {bound}m)")

    cutoff = at - timedelta(minutes=rate_window_min)
    rates: dict[str, dict] = {}
    for call in manifest.get("calls", []):
        error = call.get("error")
        if not error or not RATE_RE.search(str(error)):
            continue
        called_at = parse_time(call.get("at"))
        if called_at and called_at < cutoff:
            continue
        key = call.get("model") or "unknown"
        entry = rates.setdefault(key, {"model": key, "count": 0, "last": call.get("at")})
        entry["count"] += 1
        entry["last"] = call.get("at")
    for entry in rates.values():
        attention.append(f"{entry['model']}: {entry['count']} rate-limit errors")

    budget = manifest.get("budget", {})
    limit = budget.get("limit_usd")
    spent = float(budget.get("spent_usd", 0.0))
    pct = (spent / float(limit) * 100.0) if limit else None
    if limit and spent > float(limit):
        attention.append(f"budget exceeded: ${spent:.4f} > ${float(limit):.2f}")
    elif pct is not None and pct >= 80:
        attention.append(f"budget at {pct:.0f}%: ${spent:.4f} / ${float(limit):.2f}")

    return {
        "task": manifest.get("task"),
        "policy": manifest.get("policy", {}).get("name"),
        "critic": manifest.get("policy", {}).get("critic", "off"),
        "roles": role_metrics(manifest),
        "target": manifest.get("target"),
        "units": rows,
        "rate_limits": list(rates.values()),
        "budget": {"limit_usd": limit, "spent_usd": spent, "percent": pct},
        "attention": attention,
        "active": sum(1 for row in rows if row["state"] in ACTIVE_STATES),
        "blocked": sum(1 for row in rows if row["state"] == "blocked"),
        "merged": sum(1 for row in rows if row["state"] == "merged"),
    }


def format_status(data: dict) -> str:
    lines = [
        f"Task: {data['task']}  policy: {data['policy']}  "
        f"critic: {data.get('critic', 'off')}  target: "
        f"{data['target'].get('repo')}@{data['target'].get('ref')}",
    ]
    budget = data["budget"]
    if budget["limit_usd"]:
        lines.append(
            f"Budget: ${budget['spent_usd']:.4f} / ${float(budget['limit_usd']):.2f} "
            f"({budget['percent']:.0f}%)"
        )
    else:
        lines.append(f"Budget: ${budget['spent_usd']:.4f} / no limit")
    lines.append("")
    lines.append(
        f"{'UNIT':<12} {'STATE':<16} {'EFFORT':<8} {'ELAPSED':<9} "
        f"{'REVIEWS':<8} {'CRITIC':<12} NOTE"
    )
    for row in data["units"]:
        elapsed = "-" if row["elapsed_min"] is None else f"{row['elapsed_min']:.0f}m"
        lines.append(
            f"{row['id']:<12} {row['state']:<16} {row['effort']:<8} {elapsed:<9} "
            f"{row['reviews']:<8} {str(row.get('critic', 'off')):<12} {row['note'][:40]}"
        )
    lines.append("")
    if data["attention"]:
        lines.append("ATTENTION")
        lines.extend(f"- {item}" for item in data["attention"])
    else:
        lines.append("No overdue units, rate limits or budget warnings.")
    return "\n".join(lines)


from task_render import owner_check, render_markdown
