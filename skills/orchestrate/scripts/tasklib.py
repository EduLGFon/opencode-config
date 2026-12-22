#!/usr/bin/env python3
"""Shared task manifest, report schema and accounting helpers.

Standard library only. Every tool in this directory imports this module so the
manifest and report contracts stay in one place.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(os.environ.get("ORCHESTRATE_ROOT", "/tmp/opencode/orchestrate"))

from task_base import (
    ACTIVE_STATES,
    CRITIC_MODES,
    EFFORT_MINUTES,
    FANOUT_WARN,
    POLICIES,
    RATE_COOLDOWN_MIN,
    RATE_RE,
    REPORT_STATUSES,
    RISK_REVIEWS,
    ROLES,
    SCHEMA_VERSION,
    SEVERITIES,
    SHA_RE,
    SKILL_DIR,
    SLUG_RE,
    STATES,
    TERMINAL_STATES,
    VERDICT_ROLES,
    minutes_since,
    now,
    parse_time,
)
from task_manifest import migrate_manifest, new_manifest, unit_template
from task_models import (
    _model_details,
    _model_tables,
    active_model_fanout,
    cost_usd,
    free_twins,
    model_base,
    model_family,
    model_provider,
    model_ref,
    model_tier,
    model_variants,
    next_variant,
    price_for,
    rate_cooldowns,
    reviewer_candidates,
    suggest_fallback,
)
from task_reports import add_call, ingest_report, latest_reports
from task_status import (
    aggregate_role_metrics,
    format_role_metrics,
    format_status,
    format_usage,
    owner_check,
    render_markdown,
    role_metrics,
    status,
    usage_summary,
)
from task_storage import (
    append_event,
    briefs_dir,
    ensure_dirs,
    evidence_dir,
    load,
    manifest_path,
    reports_dir,
    save,
    task_dir,
)
from task_validation import (
    _cycles,
    path_overlap,
    validate_manifest,
    validate_report,
)
from task_verdicts import (
    approved_critic_families,
    approved_review_families,
    approved_verdict_families,
    critic_mode,
    critic_satisfied,
    required_reviews,
    unit_verdicts,
)
