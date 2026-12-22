#!/usr/bin/env python3
"""Markdown owner report rendering and G4 owner checks."""

from __future__ import annotations

from task_base import TERMINAL_STATES
from task_verdicts import (
    approved_critic_families,
    approved_review_families,
    critic_mode,
    required_reviews,
)

def render_markdown(manifest: dict) -> str:
    target = manifest.get("target", {})
    budget = manifest.get("budget", {})
    lines = [
        f"# Orchestration report: {manifest.get('task')}",
        "",
        f"- Target: `{target.get('repo')}` @ `{target.get('ref')}` (start `{target.get('start_sha')}`, "
        f"final `{target.get('final_sha') or '-'}`)",
        f"- Model policy: `{manifest.get('policy', {}).get('name')}`",
        f"- Created: {manifest.get('created_at')}  Updated: {manifest.get('updated_at')}",
        f"- Spend: ${float(budget.get('spent_usd', 0.0)):.4f}"
        + (f" / ${float(budget['limit_usd']):.2f}" if budget.get("limit_usd") else " / no limit"),
        "",
        "## Units",
        "",
        "| Unit | State | Risk | Effort | Model | Reviews | Reviewed SHA | Merge SHA |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for uid, unit in manifest.get("units", {}).items():
        lines.append(
            f"| {uid} | {unit.get('state')} | {unit.get('risk')} | {unit.get('effort')} | "
            f"`{unit.get('model') or '-'}` | {len(approved_review_families(unit))}/"
            f"{required_reviews(unit)} | `{unit.get('reviewed_sha') or '-'}` | "
            f"`{unit.get('merge_sha') or '-'}` |"
        )
    lines.append("")
    calls = manifest.get("calls", [])
    if calls:
        by_role: dict[str, float] = {}
        for call in calls:
            by_role[call.get("role", "?")] = round(
                by_role.get(call.get("role", "?"), 0.0) + float(call.get("cost_usd", 0.0)), 6
            )
        lines.append("## Spend by role")
        lines.append("")
        for role, cost in sorted(by_role.items()):
            lines.append(f"- {role}: ${cost:.4f}")
        lines.append("")
    blockers = [
        (uid, unit)
        for uid, unit in manifest.get("units", {}).items()
        if unit.get("state") == "blocked"
    ]
    if blockers:
        lines.append("## Blockers")
        lines.append("")
        for uid, unit in blockers:
            lines.append(f"- **{uid}**: {unit.get('note') or 'no reason recorded'}")
        lines.append("")
    follow_ups = [
        (uid, item)
        for uid, unit in manifest.get("units", {}).items()
        for item in unit.get("follow_ups", [])
    ]
    if follow_ups:
        lines.append("## Follow-ups")
        lines.append("")
        for uid, item in follow_ups:
            lines.append(f"- **{uid}**: {item}")
        lines.append("")
    if manifest.get("approvals"):
        lines.append("## Approvals")
        lines.append("")
        for approval in manifest["approvals"]:
            lines.append(
                f"- {approval.get('at')}: {approval.get('scope')} "
                f"{('- ' + approval['note']) if approval.get('note') else ''}"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def owner_check(manifest: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    units = manifest.get("units", {})
    if not units:
        errors.append("no units recorded")
    for uid, unit in units.items():
        state = unit.get("state")
        if state == "passed":
            errors.append(f"{uid}: passed but not merged")
        elif state not in TERMINAL_STATES:
            errors.append(f"{uid}: not terminal ({state})")
        if state == "merged":
            if not unit.get("reviewed_sha"):
                errors.append(f"{uid}: merged without reviewed_sha")
            if len(approved_review_families(unit)) < required_reviews(unit):
                errors.append(f"{uid}: merged without the required independent PASS reviews")
            if critic_mode(manifest) == "required" and not approved_critic_families(unit):
                errors.append(f"{uid}: merged without the required independent critic PASS")
        if state == "blocked" and not unit.get("note"):
            errors.append(f"{uid}: blocked without a reason")
    if not manifest.get("calls"):
        warnings.append("no calls recorded; spend is unverifiable")
    limit = manifest.get("budget", {}).get("limit_usd")
    spent = float(manifest.get("budget", {}).get("spent_usd", 0.0))
    if limit is not None and spent > float(limit):
        errors.append(f"budget exceeded: ${spent:.4f} > ${float(limit):.2f}")
    return errors, warnings
