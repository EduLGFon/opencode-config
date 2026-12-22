#!/usr/bin/env python3
"""Role specifications shared by briefs, reports, gates and the pipeline.

A role owns its report statuses, required fields and verification rules. Action
roles (worker/utility/explore) produce work; verdict roles (reviewer/critic)
produce independent PASS/FAIL/BLOCKED verdicts pinned to a reviewed SHA.
"""

from __future__ import annotations

from dataclasses import dataclass

SEVERITIES = ("blocker", "major", "minor", "nit")
BLOCKING_SEVERITIES = ("blocker", "major")


@dataclass(frozen=True)
class RoleSpec:
    name: str
    statuses: tuple[str, ...]
    family: str
    findings_required: bool = False
    family_required: bool = False
    commands_required: bool = False
    acceptance_required: bool = False
    fail_requires_blocking_finding: bool = False
    successful_status: str = "DONE"


ROLE_SPECS: dict[str, RoleSpec] = {
    "worker": RoleSpec(
        name="worker",
        statuses=("DONE", "BLOCKED", "NO-OP"),
        family="action",
        commands_required=True,
        acceptance_required=True,
        successful_status="DONE",
    ),
    "explore": RoleSpec(
        name="explore",
        statuses=("DONE", "BLOCKED", "NO-OP"),
        family="action",
    ),
    "utility": RoleSpec(
        name="utility",
        statuses=("DONE", "BLOCKED", "NO-OP"),
        family="action",
        successful_status="DONE",
    ),
    "reviewer": RoleSpec(
        name="reviewer",
        statuses=("PASS", "FAIL", "BLOCKED"),
        family="verdict",
        findings_required=True,
        family_required=True,
        commands_required=True,
        acceptance_required=True,
        fail_requires_blocking_finding=True,
        successful_status="PASS",
    ),
    "critic": RoleSpec(
        name="critic",
        statuses=("PASS", "FAIL", "BLOCKED"),
        family="verdict",
        findings_required=True,
        family_required=True,
        fail_requires_blocking_finding=True,
        successful_status="PASS",
    ),
}

ROLES = set(ROLE_SPECS)
REPORT_STATUSES = {name: set(spec.statuses) for name, spec in ROLE_SPECS.items()}
VERDICT_ROLES = {name for name, spec in ROLE_SPECS.items() if spec.family == "verdict"}
ACTION_ROLES = {name for name, spec in ROLE_SPECS.items() if spec.family == "action"}


def role_spec(role: str) -> RoleSpec:
    if role not in ROLE_SPECS:
        raise ValueError(f"unknown role: {role!r}")
    return ROLE_SPECS[role]
