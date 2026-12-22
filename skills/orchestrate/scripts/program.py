#!/usr/bin/env python3
"""Ordered multi-quest program runner.

Examples:
    program.py init --program release --repo ../app --ref main
    program.py add-quest --program release --id q1 --plan quests/q1/plan.json \
        --spec quests/q1/spec.md --objective "add retry"
    program.py status --program release --summary
    program.py run --program release --summary
    program.py next --program release --json
"""

from __future__ import annotations

import argparse
import json
import sys

import programlib


def dump(value) -> None:
    print(json.dumps(value, indent=2))


def cmd_init(args: argparse.Namespace) -> int:
    program = programlib.init_program(
        args.program,
        args.repo,
        args.ref,
        policy=args.policy,
        critic=args.critic,
        budget_usd=args.budget,
        start_sha=args.start_sha,
    )
    print(programlib.program_path(args.program))
    return 0


def cmd_add_quest(args: argparse.Namespace) -> int:
    quest = programlib.add_quest(
        args.program,
        args.id,
        args.plan,
        spec_path=args.spec or "",
        objective=args.objective or "",
        depends_on=args.depends_on or [],
        task=args.task,
    )
    print(f"{quest['id']} {quest['state']} task={quest['task']} plan={quest['plan']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    program = programlib.load(args.program)
    if args.json:
        dump(programlib.status_data(program))
    elif args.summary:
        for line in programlib.status_summary_lines(program):
            print(line)
    else:
        print(programlib.format_status(program))
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    program = programlib.load(args.program)
    brief = programlib.next_brief(program)
    if args.json:
        dump(brief)
    else:
        if not brief.get("next"):
            print(f"{args.program}: no open quests ({brief.get('state')})")
        else:
            print(f"Next quest: {brief['next']} task={brief['task']} state={brief['state']}")
            if brief.get("objective"):
                print(f"Objective: {brief['objective']}")
            print(f"Spec: {brief.get('spec') or '(none)'}")
            print(f"Plan: {brief.get('plan') or '(none)'}")
            print(f"Start SHA: {brief.get('start_sha') or '(resolve at run)'}")
            print(f"Previous handoff: {brief.get('handoff') or '(none)'}")
            print(f"Policy: {brief.get('policy')}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    runner = programlib.ProgramRunner(
        args.program,
        resume=args.resume,
        continue_independent=args.continue_independent,
        max_concurrency=args.max_concurrency,
        child_soft_s=args.child_soft_seconds,
        child_hard_s=args.child_hard_seconds,
        cleanup=args.cleanup,
    )
    result = runner.run()
    if args.json:
        dump(result)
    else:
        head = (
            f"{result['program']}: {result['state']} "
            f"{result.get('done', 0)}/{result.get('total', 0)} done"
        )
        print(head)
        for row in result.get("quests", []):
            if row.get("state") == "done":
                print(
                    f"{row.get('quest')} done final={str(row.get('final_sha') or '-')[:12]} "
                    f"handoff={row.get('handoff')}"
                )
            else:
                print(f"{row.get('quest')} {row.get('state')}: {row.get('error') or ''}")
        if result.get("blocked") and result["blocked"].get("stop_card"):
            print(f"stop card: {result['blocked']['stop_card']}")
        if args.summary:
            for row in result.get("quests", []):
                for line in row.get("summary") or []:
                    print(f"  {line}")
    return 0 if result.get("ok") else 1


def cmd_approve(args: argparse.Namespace) -> int:
    approval = programlib.approve(args.program, args.scope, args.note or "")
    dump(approval)
    return 0


def cmd_skip(args: argparse.Namespace) -> int:
    action = programlib.cancel if args.command == "cancel" else programlib.skip
    quest = action(args.program, args.quest, args.reason or "")
    print(f"{quest['id']} {quest['state']} note={quest.get('note') or ''}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create an ordered quest program")
    init.add_argument("--program", required=True)
    init.add_argument("--repo", required=True)
    init.add_argument("--ref", required=True)
    init.add_argument("--policy", choices=sorted(programlib.tasklib.POLICIES), default="default")
    init.add_argument("--critic", choices=sorted(programlib.tasklib.CRITIC_MODES), default="required")
    init.add_argument("--budget", type=float)
    init.add_argument("--start-sha")
    init.set_defaults(func=cmd_init)

    add = sub.add_parser("add-quest", help="append a pre-planned quest")
    add.add_argument("--program", required=True)
    add.add_argument("--id", required=True)
    add.add_argument("--plan", required=True, help="existing plan.py SPEC.json")
    add.add_argument("--spec", help="quest spec file recorded for the critic/handoff")
    add.add_argument("--objective")
    add.add_argument("--depends-on", action="append")
    add.add_argument("--task", help="override derived task slug")
    add.set_defaults(func=cmd_add_quest)

    status = sub.add_parser("status", help="show program and quest status")
    status.add_argument("--program", required=True)
    status.add_argument("--summary", action="store_true", help="one line per quest")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    nxt = sub.add_parser("next", help="show the next quest and handoff for a fresh session")
    nxt.add_argument("--program", required=True)
    nxt.add_argument("--json", action="store_true")
    nxt.set_defaults(func=cmd_next)

    run = sub.add_parser("run", help="run ordered quests sequentially under a supervisor")
    run.add_argument("--program", required=True)
    run.add_argument("--resume", action="store_true")
    run.add_argument("--continue-independent", action="store_true")
    run.add_argument("--max-concurrency", type=int, default=4)
    run.add_argument("--summary", action="store_true", help="print bounded pipeline summary tail")
    run.add_argument("--json", action="store_true")
    run.add_argument("--cleanup", action="store_true", help="pass --cleanup to the pipeline")
    run.add_argument("--child-soft-seconds", type=float)
    run.add_argument("--child-hard-seconds", type=float)
    run.set_defaults(func=cmd_run)

    approve = sub.add_parser("approve", help="record an owner approval for the program")
    approve.add_argument("--program", required=True)
    approve.add_argument("--scope", required=True)
    approve.add_argument("--note")
    approve.set_defaults(func=cmd_approve)

    for command, help_text in (
        ("skip", "mark a quest skipped"),
        ("cancel", "mark a quest cancelled"),
    ):
        item = sub.add_parser(command, help=help_text)
        item.add_argument("--program", required=True)
        item.add_argument("--quest", required=True)
        item.add_argument("--reason")
        item.set_defaults(func=cmd_skip)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (programlib.ProgramError, ValueError, FileNotFoundError, OSError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
