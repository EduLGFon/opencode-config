#!/usr/bin/env python3
"""Render self-contained subagent briefs from an orchestration task manifest.

A subagent starts with a fresh context and sees only this packet, never the
orchestrator's conversation. Every brief opens with the `pwd` assertion because
the `subagent` tool has no working-directory parameter.

Examples:
    brief.py --task demo --unit u1 --role worker
    brief.py --task demo --unit u1 --role reviewer \
        --model opencode-go/beam-contributor#max --implementer-family beam
    brief.py --task demo --unit u1 --role utility \
        --out /tmp/opencode/orchestrate/demo/briefs/u1-utility.md
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import tasklib
from brief_context import (
    FORBIDDEN_READONLY,
    FORBIDDEN_WRITER,
    REQUIRED_FIELDS,
    SHA_TEXT,
    STATUS_SCHEMA,
    STATUS_TEXT,
    resolve,
)
from brief_render import (
    RENDERERS,
    build,
    finish,
    model_line,
    pwd_assertion,
    render_critic,
    render_explore,
    render_reviewer,
    render_utility,
    render_worker,
    report_contract,
    review_check_scope,
)

def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--task", required=True, help="task slug in ORCHESTRATE_ROOT")
    parser.add_argument("--unit", required=True, help="unit id in the manifest")
    parser.add_argument("--role", required=True, choices=sorted(tasklib.ROLES), help="brief role")
    parser.add_argument(
        "--model",
        help="implementer model for reviewer briefs; model override for other roles",
    )
    parser.add_argument(
        "--implementer-family",
        help="implementer family for reviewer briefs; overrides the manifest",
    )
    parser.add_argument(
        "--out",
        help="write the brief to this exact path instead of stdout (never defaults into the worktree)",
    )


def run(args: argparse.Namespace) -> int:
    text = build(
        args.task,
        args.unit,
        args.role,
        model=args.model,
        implementer_family=args.implementer_family,
    )
    if args.out:
        out = Path(args.out)
        if str(out.parent) not in ("", "."):
            out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(args.out)
    else:
        sys.stdout.write(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="brief.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ValueError, FileNotFoundError, json.JSONDecodeError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
