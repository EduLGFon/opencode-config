#!/usr/bin/env python3
"""Reviewer and critic brief renderers."""

from __future__ import annotations

from brief_common import finish, model_line, pwd_assertion, report_contract
from brief_context import (
    FORBIDDEN_READONLY,
    STATUS_TEXT,
)

def review_check_scope(ctx: dict) -> str:
    """Normal-risk units get a diff-scoped review; risk classes get the full suite."""
    if ctx["reviews_needed"] > 1:
        return (
            "Run the full build, format (check mode), lint/analyze and full test suite\n"
            "  yourself; this is a risk unit."
        )
    return (
        "Review the diff only. Do not run the full suite by default: run the changed\n"
        "  tests and their nearest dependants, and a format/lint check scoped to the\n"
        "  changed files where the tool supports it. Widen to a broader build or suite\n"
        "  only when a changed shared file can affect it; state why in the report."
    )


def render_reviewer(ctx: dict) -> str:
    if ctx["reviews_needed"] > 1:
        risk_rule = (
            f"Risk rule: this is a {ctx['risk']} unit. Two reviewers from two distinct families "
            f"other than the implementer's ({ctx['family']}) review it independently; they do not "
            "share findings; both must return PASS; any disagreement is FAIL."
        )
    else:
        risk_rule = (
            "Risk rule: normal-risk units need one independent reviewer. Security, persistent-data "
            "and public-api units require two reviewers from two distinct families other than the "
            "implementer's; they never share findings and any disagreement is FAIL."
        )
    lines = [
        f"# Reviewer brief: {ctx['task']} / {ctx['unit']}",
        "",
        "Review this worktree read-only. Do not edit files.",
        "",
        f"Objective: {ctx['objective']}",
        "",
        f"Worktree: {ctx['worktree']}",
        f"Base SHA: {ctx['base']}",
        f"Reviewed SHA: {ctx['worker_sha']}",
        f"Branch: {ctx['branch'] or '(branch not recorded)'}",
        f"Worker session: {ctx['session'] or '(not recorded)'}",
        f"Implementer model: {ctx['model']}",
        f"Implementer family: {ctx['family']}",
        f"Model policy: {ctx['policy']}",
        f"Depends on: {', '.join(ctx['depends_on']) or 'none'}",
        f"Contracts: {'; '.join(ctx['contracts']) or 'none'}",
        f"Resource isolation: {ctx['resource_isolation'] or 'none'}",
        f"Context packet: {ctx['context'] or '(none provided; use the diff only)'}",
        "Owned paths:",
    ]
    lines.extend(f"- {path}" for path in ctx["owned_paths"])
    lines.extend(
        (
            "",
            pwd_assertion(ctx["worktree"]),
            "",
            "Do:",
            "- Confirm `git rev-parse HEAD` equals the reviewed SHA before starting.",
            "- Confirm your model family differs from the implementer's. If it does not, return",
            "  BLOCKED; do not run a non-independent review.",
            f"- Inspect the diff {ctx['base']}..{ctx['worker_sha']} and the changed files; do not",
            "  re-read the whole repo. Never trust the implementer's report.",
            f"- {review_check_scope(ctx)}",
            "- Treat a behavior change without a new test or explicit manual acceptance evidence as",
            "  a major finding. For bug fixes verify the regression test would fail without the fix;",
            "  a skipped test is not behavior evidence.",
            "- Require acceptance[].method (test, manual or command) and concrete steps plus observed",
            "  result for manual evidence.",
            "- Do not modify tracked files. Clean up untracked artifacts you create; never delete",
            "  pre-existing untracked files you did not create.",
            "- Use only the assigned ports/temp DBs/dirs; never touch shared data.",
            "- Rerun a failing check once to distinguish a flake from a real failure; fail a check",
            "  that fails twice.",
            "- Verify acceptance criteria one by one.",
            "- Report only defects that survive falsification; no style, naming or formatting",
            "  findings.",
            "- Account for every changed file and every acceptance criterion; an unexamined",
            "  changed file blocks PASS.",
            "- One complete pass: report every substantiated blocker and major you can identify;",
            "  do not hold findings for a later round.",
            "- Classify findings: blocker (wrong result, security, data loss, acceptance failure),",
            "  major (bug, regression, missing requirement or production cost trap),",
            "  minor (test or evidence gap that does not block),",
            "  nit (a small clarity or maintainability nudge, never formatting).",
            "- Treat pre-existing issues outside the diff as follow-ups, not failures.",
            "",
            risk_rule,
            "",
            "Acceptance:",
        )
    )
    if ctx["acceptance"]:
        if ctx["reviews_needed"] > 1:
            lines.extend(f"- {item} must exit 0." for item in ctx["acceptance"])
        else:
            lines.extend(
                f"- {item} (verify against the diff and worker evidence; run it only if the review scope calls for it)"
                for item in ctx["acceptance"]
            )
    else:
        lines.append("- (none recorded; verify the objective directly from the diff)")
    lines.extend(
        (
            "",
            "Forbidden:",
        )
    )
    lines.extend(f"- {item}" for item in FORBIDDEN_READONLY)
    lines.extend(
        (
            "",
            "Report:",
            f"Line 1: {STATUS_TEXT[ctx['role']]}.",
            "PASS requires your commands green and no blocker or major finding;",
            "a FAIL report needs at least one blocker or major finding.",
            "Then: the reviewed SHA, every command with its exit code, findings by severity with",
            "file:line, acceptance evidence, flaky reruns, and out-of-scope follow-ups.",
            "",
            report_contract(ctx),
        )
    )
    return finish(lines)


def render_critic(ctx: dict) -> str:
    quest_lines = []
    if ctx.get("quest_objective"):
        quest_lines.append(f"Quest objective: {ctx['quest_objective']}")
    if ctx.get("quest_id"):
        quest_lines.append(f"Quest id: {ctx['quest_id']}")
    quest_lines.append(f"Quest spec: {ctx.get('quest_spec') or '(not recorded)'}")
    if ctx.get("reviewer_report"):
        quest_lines.append(f"Reviewer PASS report: {ctx['reviewer_report']}")
    else:
        quest_lines.append("Reviewer PASS report: (not recorded; assume correctness passed)")
    findings = ctx.get("reviewer_findings") or []
    if findings:
        quest_lines.append(
            "Reviewer findings already reported (do not repeat these; report only novel gaps or contradictions):"
        )
        for finding in findings[:20]:
            location = ""
            if finding.get("file"):
                location = f" {finding['file']}:{finding.get('line', 0)}"
            message = str(finding.get("message") or "").replace("\n", " ")[:240]
            quest_lines.append(f"- {finding.get('severity')}{location}: {message}")
    else:
        quest_lines.append("Reviewer findings already reported: (none or report unavailable)")
    lines = [
        f"# Critic brief: {ctx['task']} / {ctx['unit']}",
        "",
        "Critique this implementation read-only. Do not edit files.",
        "The reviewer already checked correctness, tests and acceptance. Your job is",
        "to decide whether this is the right implementation for the quest before merge.",
        "",
        f"Unit objective: {ctx['objective']}",
        *quest_lines,
        f"Worktree: {ctx['worktree']}",
        f"Base SHA: {ctx['base']}",
        f"Reviewed SHA: {ctx['worker_sha']}",
        f"Branch: {ctx['branch'] or '(branch not recorded)'}",
        f"Worker session: {ctx['session'] or '(not recorded)'}",
        f"Implementer model: {ctx['model']}",
        f"Implementer family: {ctx['family']}",
        f"Model policy: {ctx['policy']}",
        f"Depends on: {', '.join(ctx['depends_on']) or 'none'}",
        f"Contracts: {'; '.join(ctx['contracts']) or 'none'}",
        f"Resource isolation: {ctx['resource_isolation'] or 'none'}",
        f"Context packet: {ctx['context'] or '(none provided; use the diff only)'}",
        "Owned paths:",
    ]
    lines.extend(f"- {path}" for path in ctx["owned_paths"])
    lines.extend(
        (
            "",
            pwd_assertion(ctx["worktree"]),
            "",
            "Do:",
            "- Confirm `git rev-parse HEAD` equals the reviewed SHA before starting.",
            "- Confirm your model family differs from the implementer's. If it does not, return",
            "  BLOCKED; do not run a non-independent critique.",
            "- Read the quest spec and context packet when present; inspect the diff",
            f"  {ctx['base']}..{ctx['worker_sha']} and the changed files. Do not trust the implementer's report.",
            "- Compare against the reviewer report and findings; do not repeat findings already reported.",
            "  Report only novel gaps, contradictions, or unexamined risks.",
            "- Critique only these dimensions: quest intent fit, design and integration with existing",
            "  patterns/contracts, hidden assumptions and edge cases, security/privacy/UX risk,",
            "  scope discipline and unnecessary complexity, and evidence gaps left by the reviewer.",
            "- You may run targeted commands to verify a specific concern, but do not rerun the full",
            "  test suite by default; the reviewer owns command evidence.",
            "- Report only defects that survive falsification. State the concrete failure or cost:",
            "  input or sequence, what breaks, and the consequence. Cite file:line.",
            "- No style, naming, formatting or 'I would have written it differently' findings.",
            "  Anything a linter or formatter catches is not a finding.",
            "- Do not request new features or scope outside the quest; record those as follow-ups.",
            "- Pre-existing issues outside the diff are follow-ups, not failures.",
            "- Classify each finding: blocker (breaks quest intent, security, data loss, wrong design",
            "  with immediate production cost), major (concrete failure, regression, or missing",
            "  requirement with a named consequence), minor or nit (advisory). Dead code, speculative",
            "  abstraction or duplication is minor unless it causes a concrete failure or contract",
            "  cost. Optional category: objective, design, scope, risk, evidence, maintainability.",
            "- PASS requires zero blockers and zero majors. FAIL requires at least one blocker or major.",
            "",
            "Acceptance:",
        )
    )
    if ctx["acceptance"]:
        lines.extend(f"- {item}" for item in ctx["acceptance"])
    else:
        lines.append("- (none recorded; verify the quest objective directly from the spec and diff)")
    lines.extend(("", "Forbidden:"))
    lines.extend(f"- {item}" for item in FORBIDDEN_READONLY)
    lines.extend(
        (
            "",
            "Report:",
            f"Line 1: {STATUS_TEXT[ctx['role']]}.",
            "Then: the reviewed SHA, findings by severity with file:line and concrete failure scenario,",
            "advisory follow-ups, and why PASS is justified when there are no blocking findings.",
            "",
            report_contract(ctx),
        )
    )
    return finish(lines)
