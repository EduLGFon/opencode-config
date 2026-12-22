#!/usr/bin/env python3
"""Role-tagged verdict and review-requirement helpers."""

from __future__ import annotations

from task_base import CRITIC_MODES, RISK_REVIEWS
from task_models import model_family

def required_reviews(unit: dict) -> int:
    return RISK_REVIEWS.get(unit.get("risk", "normal"), 1)


def unit_verdicts(unit: dict, role: str | None = None) -> list[dict]:
    """Role-tagged verdicts, with read compatibility for v1 reviewer_verdicts."""
    values: list[dict] = []
    raw = unit.get("verdicts")
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            entry_role = entry.get("role") or "reviewer"
            if role is None or entry_role == role:
                values.append(entry)
    if role in (None, "reviewer"):
        legacy = unit.get("reviewer_verdicts")
        if isinstance(legacy, list):
            for entry in legacy:
                if isinstance(entry, dict):
                    values.append(entry)
    return values


def approved_verdict_families(unit: dict, role: str = "reviewer") -> list[str]:
    """Independent PASS families for one verdict role on the current SHA."""
    implementer = unit.get("implementer_family")
    current_sha = unit.get("worker_sha") or unit.get("reviewed_sha")
    families: list[str] = []
    for verdict in unit_verdicts(unit, role):
        family = model_family(verdict.get("model")) or verdict.get("family")
        if verdict.get("verdict") != "PASS" or not family:
            continue
        if implementer and family == implementer:
            continue
        if current_sha and verdict.get("sha") != current_sha:
            continue
        if family not in families:
            families.append(family)
    return families


def approved_review_families(unit: dict) -> list[str]:
    return approved_verdict_families(unit, "reviewer")


def approved_critic_families(unit: dict) -> list[str]:
    return approved_verdict_families(unit, "critic")


def critic_mode(manifest: dict) -> str:
    policy = manifest.get("policy") or {}
    mode = policy.get("critic") if isinstance(policy, dict) else None
    return mode if mode in CRITIC_MODES else "off"


def critic_satisfied(manifest: dict, unit: dict) -> bool:
    if critic_mode(manifest) != "required":
        return True
    return bool(approved_critic_families(unit))
