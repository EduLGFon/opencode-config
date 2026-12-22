#!/usr/bin/env python3
"""Shared task constants and time helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import roles

SKILL_DIR = Path(__file__).resolve().parent.parent
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
RATE_RE = re.compile(r"429|rate.?limit|quota|too many requests|resource_exhausted|usage limit|limit reached", re.I)

SCHEMA_VERSION = 2
POLICIES = {"default", "tier2-only"}
CRITIC_MODES = {"required", "advisory", "off"}
STATES = {
    "planned",
    "ready",
    "running",
    "review_ready",
    "reviewing",
    "critiquing",
    "changes_requested",
    "passed",
    "blocked",
    "noop",
    "merged",
    "discarded",
}
ACTIVE_STATES = {
    "ready",
    "running",
    "review_ready",
    "reviewing",
    "critiquing",
    "changes_requested",
}
TERMINAL_STATES = {"merged", "blocked", "noop", "discarded"}
EFFORT_MINUTES = {"low": 15, "medium": 30, "high": 60, "xhigh": 60, "max": 90}
RISK_REVIEWS = {"normal": 1, "security": 2, "persistent-data": 2, "public-api": 2}
RATE_COOLDOWN_MIN = 10
FANOUT_WARN = 2
ROLES = roles.ROLES
REPORT_STATUSES = roles.REPORT_STATUSES
SEVERITIES = set(roles.SEVERITIES)
VERDICT_ROLES = roles.VERDICT_ROLES


# --------------------------------------------------------------------------- time


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def minutes_since(value: str | None, at: datetime | None = None) -> float | None:
    start = parse_time(value)
    if start is None:
        return None
    end = at or datetime.now(timezone.utc)
    return max(0.0, (end - start).total_seconds() / 60.0)
