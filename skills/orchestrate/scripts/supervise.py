#!/usr/bin/env python3
"""Live subagent supervision for orchestration tasks.

Wraps `opencode api` (method-path form) so the orchestrator can observe and stop
only the sessions its own task launched. Read-only except for `interrupt`,
`cancel-job` and `orphans --cancel`, which are scoped to sessions recorded in the
task manifest.

Examples:
    supervise.py status --task demo
    supervise.py status --task demo --json --unit u1
    supervise.py probe --task demo --record
    supervise.py orphans --task demo
    supervise.py orphans --task demo --all --cancel --reason "stale test run"
    supervise.py interrupt --task demo --unit u1 --reason "rate limited, retrying"
    supervise.py cancel-job --task demo --job sh_abc123

`OPENCODE_LOG` overrides the server log path (tests and custom locations).
`ORCHESTRATE_ROOT` overrides the task root, as with the other scripts.

Exit codes: 0 clean (probe: no limits, orphans: none or all cancelled),
1 attention (probe found limits, orphans found or partially cancelled),
2 usage error, API failure or scope refusal.
"""

from __future__ import annotations

import argparse
import json
import sys

from supervise_actions import cmd_cancel_job, cmd_interrupt
from supervise_api import (
    API_TIMEOUT,
    LOG_LINES_DEFAULT,
    LOG_WINDOW_MIN,
    TS_RE,
    api,
    check_caller,
    check_scope,
    fetch_active,
    job_age_min,
    known_sessions,
    log_hits,
    log_path,
    message_hits,
    parent_chain,
    pipeline_sessions,
    session_live,
    tail_lines,
)
from supervise_status import cmd_orphans, cmd_probe, cmd_status

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="live state of task sessions and jobs")
    status.add_argument("--task", required=True)
    status.add_argument("--unit")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    probe = sub.add_parser("probe", help="detect live rate limits for task sessions")
    probe.add_argument("--task", required=True)
    probe.add_argument("--unit")
    probe.add_argument("--json", action="store_true")
    probe.add_argument("--log-lines", type=int, default=LOG_LINES_DEFAULT)
    probe.add_argument("--log-window", type=int, default=LOG_WINDOW_MIN)
    probe.add_argument("--record", action="store_true", help="record hits as rate-limit calls")
    probe.set_defaults(func=cmd_probe)

    orphans = sub.add_parser(
        "orphans", help="list running shell jobs whose owning session is idle"
    )
    orphans.add_argument("--task", required=True)
    orphans.add_argument("--json", action="store_true")
    orphans.add_argument("--all", action="store_true", help="scan every job on the server")
    orphans.add_argument(
        "--min-age", type=float, default=5.0, metavar="MIN", help="minimum job age (default 5)"
    )
    orphans.add_argument("--cancel", action="store_true", help="cancel each discovered orphan")
    orphans.add_argument(
        "--cancel-suspects", action="store_true",
        help="with --cancel, also cancel shells still owned by an active session (hung builds/tests)",
    )
    orphans.add_argument(
        "--reason", default="orphaned background shell", help="audit reason for --cancel"
    )
    orphans.add_argument("--allow-foreign", action="store_true")
    orphans.set_defaults(func=cmd_orphans)

    interrupt = sub.add_parser("interrupt", help="interrupt one task session")
    interrupt.add_argument("--task", required=True)
    group = interrupt.add_mutually_exclusive_group(required=True)
    group.add_argument("--unit")
    group.add_argument("--session")
    interrupt.add_argument("--reason", required=True)
    interrupt.add_argument("--caller", help="calling session; target must be in its subtree")
    interrupt.add_argument("--allow-foreign", action="store_true")
    interrupt.set_defaults(func=cmd_interrupt)

    cancel = sub.add_parser("cancel-job", help="cancel one background job")
    cancel.add_argument("--task", required=True)
    cancel.add_argument("--job", required=True)
    cancel.add_argument("--caller", help="calling session; job must be in its subtree")
    cancel.add_argument("--allow-foreign", action="store_true")
    cancel.set_defaults(func=cmd_cancel_job)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, json.JSONDecodeError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
