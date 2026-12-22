#!/usr/bin/env python3
"""Pipeline CLI parser, summary formatter and main entry point."""

from __future__ import annotations

import argparse
import json
import sys


def summary_lines(result: dict) -> list[str]:
    """Compact one-line-per-unit output for the orchestrator."""
    units = result.get("units")
    if isinstance(units, dict):
        head = f"{result.get('task')}: {'ok' if result.get('ok') else 'failed'}"
        if "merged" in result:
            head += f" merged={result['merged']}"
        if result.get("target"):
            head += f" target={str(result['target'])[:12]}"
        lines = [head]
        for uid in sorted(units):
            item = units[uid] or {}
            action = item.get("action") or "unknown"
            detail = ""
            if item.get("merge_sha"):
                detail = f" merge={str(item['merge_sha'])[:12]}"
            elif item.get("error"):
                detail = f": {item['error']}"
            lines.append(f"{uid} {action}{detail}")
        if result.get("owner_ok") is False:
            lines.append("owner: FAIL")
        return lines
    action = result.get("action") or ("ok" if result.get("ok") else "failed")
    detail = ""
    if result.get("merge_sha"):
        detail = f" merge={str(result['merge_sha'])[:12]}"
    elif result.get("error"):
        detail = f": {result['error']}"
    return [f"{result.get('unit') or result.get('task')}: {action}{detail}"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    unit = sub.add_parser("run-unit", help="drive one unit to merged or a stopped state")
    unit.add_argument("--task", required=True)
    unit.add_argument("--unit", required=True)
    unit.add_argument("--resume", action="store_true")
    unit.add_argument("--cleanup", action="store_true", help="trash the worktree after merge when approved")
    unit.add_argument("--summary", action="store_true", help="compact one-line-per-unit output")
    unit.add_argument("--json", action="store_true")
    task = sub.add_parser("run-task", help="drive every ready unit in waves")
    task.add_argument("--task", required=True)
    task.add_argument("--max-concurrency", type=int, default=4)
    task.add_argument("--resume", action="store_true")
    task.add_argument("--cleanup", action="store_true", help="trash merged worktrees when approved")
    task.add_argument("--summary", action="store_true", help="compact one-line-per-unit output")
    task.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    import agentapi
    from pipeline import Pipeline
    from pipeline_support import PipelineError

    args = build_parser().parse_args(argv)
    pipeline = Pipeline(args.task, cleanup=getattr(args, "cleanup", False))
    try:
        if args.command == "run-unit":
            pipeline.acquire()
            try:
                result = pipeline.run_unit(args.unit, resume=args.resume)
            finally:
                pipeline.release()
        else:
            result = pipeline.run_task(args.max_concurrency, resume=args.resume)
    except (PipelineError, agentapi.ApiError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.summary:
        for line in summary_lines(result):
            print(line)
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        action = result.get("action") or ("ok" if result.get("ok") else "failed")
        print(f"{args.task}: {action}")
        if result.get("error"):
            print(result["error"])
    return 0 if result.get("action") in ("merged", "passed", "noop") or result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
