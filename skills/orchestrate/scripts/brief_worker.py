#!/usr/bin/env python3
"""Worker, explore and utility brief renderers."""

from __future__ import annotations

from brief_common import finish, model_line, pwd_assertion, report_contract
from brief_context import (
    FORBIDDEN_READONLY,
    FORBIDDEN_WRITER,
    STATUS_TEXT,
)

def render_worker(ctx: dict) -> str:
    lines = [
        f"# Worker brief: {ctx['task']} / {ctx['unit']}",
        "",
        f"Objective: {ctx['objective']}",
        "",
        f"Worktree: {ctx['worktree']}",
        f"Base: {ctx['base']}",
        f"Branch: {ctx['branch']}",
        f"Session: {ctx['session'] or '(not recorded; the orchestrator sets it at launch)'}",
        f"Depends on: {', '.join(ctx['depends_on']) or 'none'}",
        f"Contracts: {'; '.join(ctx['contracts']) or 'none'}",
        f"Resource isolation: {ctx['resource_isolation'] or 'none'}",
        f"Model policy: {ctx['policy']}",
    ]
    model = model_line(ctx)
    if model:
        lines.append(model)
    lines.extend(
        (
            "",
            pwd_assertion(ctx["worktree"]),
            "",
            "Owned paths (edit only these):",
        )
    )
    lines.extend(f"- {path}" for path in ctx["owned_paths"])
    lines.extend(
        (
            "",
            f"Context: {ctx['context'] or '(none provided)'}",
            "",
            "Constraints:",
            "- Read the repo instruction files (AGENTS.md or docs/AGENTS.md) and follow them.",
            "- No new packages unless stated.",
            "- Shell: set workdir to the worktree; for commands expected past 90s set an explicit timeout (e.g. 180000ms) and handle background notices via the job list, never poll in a loop.",
            f"- Effort {ctx['effort']}: treat {ctx['effort_bound']} minutes as the stall bound; report BLOCKED before it slips.",
            f"- Risk {ctx['risk']}: this unit needs {ctx['reviews_needed']} independent review(s) from families other than the implementer's.",
            "- Commit all intended files in the worktree with a clear message; do not push.",
            "- Before DONE, re-read your diff against the objective and map every behavior change",
            "  to a test or explicit manual evidence in your report.",
            "- For bug fixes add a regression test that fails before the fix and passes after; record",
            "  the base-failure evidence. A skipped test is not behavior evidence.",
            "- Set acceptance[].method to test, manual or command; manual evidence states steps and",
            "  observed result.",
            "- All commits must use the global `user.name` and `user.email`: no per-repo",
            "  `user.*` config, no `-c user.*` or `--author` overrides, no `GIT_AUTHOR_*` /",
            "  `GIT_COMMITTER_*` env vars. If the global identity is missing, report BLOCKED.",
            "- Do not merge the integration target into your branch. The orchestrator rebases.",
            "- If you need a file outside your owned paths, or a contract must change, stop and",
            "  report BLOCKED instead of expanding scope.",
            "- Before reporting DONE, `git status --porcelain` must be empty and you must report",
            "  the HEAD SHA.",
            "- Report only observed results; a check you did not run is not a pass.",
            "- If the objective is already satisfied with no changes, report NO-OP.",
            "- If BLOCKED, do not commit a partial guess.",
            "",
            "Acceptance:",
        )
    )
    if ctx["acceptance"]:
        lines.extend(f"- {item} must exit 0." for item in ctx["acceptance"])
    else:
        lines.append("- (none recorded; agree the acceptance checks with the owner before reporting DONE)")
    lines.extend(
        (
            "",
            "Forbidden:",
        )
    )
    lines.extend(f"- {item}" for item in FORBIDDEN_WRITER)
    lines.extend(
        (
            "",
            "Report:",
            f"Line 1: {STATUS_TEXT[ctx['role']]}.",
            "Then: files changed, commands run with exit codes, acceptance evidence, HEAD SHA,",
            "`git status --porcelain` result, open issues, and anything the reviewer must know.",
            "",
            report_contract(ctx),
        )
    )
    return finish(lines)


def render_explore(ctx: dict) -> str:
    lines = [
        f"# Explore brief: {ctx['task']} / {ctx['unit']}",
        "",
        "Read-only investigation. Do not edit files.",
        "",
        f"Objective: {ctx['objective']}",
        "",
        f"Root: {ctx['root']}",
        f"Model policy: {ctx['policy']}",
    ]
    model = model_line(ctx)
    if model:
        lines.append(model)
    lines.extend(
        (
            "",
            pwd_assertion(ctx["root"], "root"),
            "",
            "Scope:",
        )
    )
    if ctx["owned_paths"]:
        lines.extend(f"- {path}" for path in ctx["owned_paths"])
    else:
        lines.append("- the whole repo")
    lines.extend(
        (
            "",
            "Budget: stop when the objective is answered; inspect at most 20 files.",
            "",
            "Report:",
            f"Line 1: {STATUS_TEXT[ctx['role']]}.",
            "Then: direct answers with file:line evidence, relevant existing patterns and",
            "commands, unknowns and risks, no recommendations unless asked.",
            "",
            report_contract(ctx),
        )
    )
    return finish(lines)


def render_utility(ctx: dict) -> str:
    lines = [
        f"# Utility brief: {ctx['task']} / {ctx['unit']}",
        "",
        "Low-effort task only.",
        "",
        f"Task: {ctx['objective']}",
        f"Worktree/Root: {ctx['root']}",
        f"Model policy: {ctx['policy']}",
    ]
    model = model_line(ctx)
    if model:
        lines.append(model)
    lines.extend(
        (
            "",
            pwd_assertion(ctx["root"]),
            "",
            "Owned paths (edit only these):",
        )
    )
    lines.extend(f"- {path}" for path in ctx["owned_paths"])
    lines.extend(
        (
            "",
            "Make only the minimal requested change. Do not implement features, change product",
            "logic, push, or read .env/secrets. If no change is needed, report NO-OP. If you",
            "changed files, commit them using the global `user.name` and `user.email` (no",
            "per-repo `user.*` config, no `-c user.*` or `--author` overrides, no `GIT_AUTHOR_*` /",
            "`GIT_COMMITTER_*` env vars) and report the HEAD SHA and `git status --porcelain`.",
            "",
            "Constraints:",
            "- Commit changed files with a clear message; do not push.",
            "- All commits must use the global `user.name` and `user.email` (same overrides ban as above).",
            "- Report only observed results; a check you did not run is not a pass.",
            "- Do not merge the integration target into any branch.",
            "",
            "Forbidden:",
        )
    )
    lines.extend(f"- {item}" for item in FORBIDDEN_WRITER)
    lines.extend(
        (
            "- implementing features or changing product logic",
            "",
            "Report:",
            f"Line 1: {STATUS_TEXT[ctx['role']]}.",
            "Then: commands run with exit codes, files touched, HEAD SHA and status.",
            "",
            report_contract(ctx),
        )
    )
    return finish(lines)
