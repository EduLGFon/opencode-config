#!/usr/bin/env python3
"""Task usage, status, owner report and markdown rendering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from task_base import (
    ACTIVE_STATES,
    EFFORT_MINUTES,
    RATE_RE,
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
