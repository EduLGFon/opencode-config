#!/usr/bin/env python3
"""Brief markdown renderer registry and build entry point."""

from __future__ import annotations

from brief_common import finish, model_line, pwd_assertion, report_contract
from brief_context import resolve
from brief_verdict import render_critic, render_reviewer, review_check_scope
from brief_worker import render_explore, render_utility, render_worker

RENDERERS = {
    "worker": render_worker,
    "reviewer": render_reviewer,
    "critic": render_critic,
    "explore": render_explore,
    "utility": render_utility,
}


def build(
    task: str,
    uid: str,
    role: str,
    model: str | None = None,
    implementer_family: str | None = None,
) -> str:
    """Render one brief as Markdown."""
    ctx = resolve(task, uid, role, model=model, implementer_family=implementer_family)
    return RENDERERS[role](ctx)
