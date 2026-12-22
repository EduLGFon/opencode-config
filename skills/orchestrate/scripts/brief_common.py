#!/usr/bin/env python3
"""Shared brief rendering helpers."""

from __future__ import annotations

import json

from brief_context import SHA_TEXT, STATUS_SCHEMA

def pwd_assertion(path: str, label: str = "worktree") -> str:
    return (
        f"First: run `pwd`. If it is not the {label}, every shell command must either\n"
        f"pass workdir={path} or start with `cd {path} &&`."
    )


def model_line(ctx: dict) -> str | None:
    if not ctx["model"]:
        return None
    tier = ctx["tier"] if ctx["tier"] is not None else "unknown"
    family = ctx["family"] or "unknown"
    return f"Model: {ctx['model']} (family {family}, tier {tier})"


def report_contract(ctx: dict) -> str:
    example = {
        "version": 1,
        "unit": ctx["unit"],
        "role": ctx["role"],
        "status": STATUS_SCHEMA[ctx["role"]],
        "sha": SHA_TEXT[ctx["role"]],
        "files": ["changed/path"],
        "commands": [{"cmd": "exact command", "exit": 0, "duration_s": 0.0}],
        "acceptance": [
            {
                "criterion": "criterion",
                "evidence": "observed evidence",
                "pass": True,
                "method": "test",
            }
        ],
        "findings": [
            {
                "severity": "blocker | major | minor | nit",
                "file": "path",
                "line": 0,
                "message": "what and where",
            }
        ],
        "usage": {"tokens_in": 0, "tokens_out": 0},
        "model": ctx["model"] or "provider/model#variant actually used",
        "tier": ctx["tier"] if ctx["tier"] is not None else 0,
        "family": ctx["family"] or "model family",
        "notes": "short factual note",
        "next": "what should happen next",
    }
    lines = [
        "Report contract (the JSON block is the last thing in the response, in one",
        "fenced json block):",
        "",
        "```json",
        json.dumps(example, indent=2),
        "```",
        "",
        "Rules:",
        "- DONE requires every command to exit 0 and every acceptance item to pass.",
        "- PASS requires no blocker and no major finding; BLOCKED is never counted as a PASS.",
    ]
    if ctx["role"] in ("reviewer", "critic"):
        lines.extend(
            (
                "- findings is required, ordered by severity with file:line; family is required (your model family).",
                "- State the reviewed SHA you verified; a report for another SHA is void.",
                "- FAIL requires at least one blocker or major finding.",
            )
        )
        if ctx["role"] == "critic":
            lines.append("- Commands and acceptance are optional for a critic.")
    elif ctx["role"] == "worker":
        lines.append(
            "- Report the HEAD SHA and a clean `git status --porcelain`; BLOCKED means no partial commit."
        )
        lines.append(
            "- For bug fixes include a regression test that fails before the fix and passes after; record the base-failure evidence and never count a skipped test as behavior evidence."
        )
        lines.append(
            "- Set acceptance[].method to test, manual or command; manual evidence must state steps and observed result."
        )
    else:
        lines.append(
            "- commands and acceptance are optional for this role; sha is null unless you committed."
        )
    lines.extend(
        (
            "- Use severities blocker, major, minor, nit; cap minor and nit findings at 5 each.",
            "- Leave usage zero; the orchestrator or pipeline records real session tokens.",
        "- Never include secrets, tokens, customer data or .env content; redact sensitive output.",
        )
    )
    return "\n".join(lines)


def finish(lines: list[str]) -> str:
    text = "\n".join(lines).rstrip()
    return text + "\n"
