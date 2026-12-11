#!/usr/bin/env python3
"""Compare or fix the model variant pinned to the current OpenCode session.

A session keeps the model it started with. Editing agents/orchestrator.md does
not retune an open session, so a stale session can run at a more expensive
variant than the config says. Run this at session start.

Usage:
    session.py show
    session.py check [--agent orchestrator]
    session.py set --model provider/model#variant
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import agentapi

ROOT = Path(__file__).resolve().parents[3]
AGENTS_DIR = ROOT / "agents"


def agent_model(name: str) -> str:
    path = AGENTS_DIR / f"{name}.md"
    if not path.is_file():
        raise ValueError(f"agent not found: {path}")
    match = re.search(r"^model:\s*(\S+)\s*$", path.read_text(), re.MULTILINE)
    if not match:
        raise ValueError(f"agent {name} has no model")
    return match.group(1)


def session_id(value: str | None) -> str:
    sid = value or os.environ.get("OPENCODE_SESSION_ID")
    if not sid:
        raise ValueError("no session; pass --session or set OPENCODE_SESSION_ID")
    return sid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("show", "check", "set"))
    parser.add_argument("--session")
    parser.add_argument("--agent", default="orchestrator")
    parser.add_argument("--model")
    args = parser.parse_args(argv)

    api = agentapi.AgentApi()
    try:
        sid = session_id(args.session)
        if args.command == "show":
            current = api.call("get", f"/api/session/{sid}").get("model")
            print(agentapi.format_model(current) or "unknown")
            return 0
        if args.command == "set":
            if not args.model:
                raise ValueError("set requires --model")
            api.switch_model(sid, args.model)
            print(f"{sid}: {args.model}")
            return 0

        expected = agent_model(args.agent)
        current = agentapi.format_model(
            api.call("get", f"/api/session/{sid}").get("model")
        )
        if current == expected:
            print(f"{sid}: {current} matches {args.agent}")
            return 0
        print(f"{sid}: {current or 'unknown'} differs from {args.agent}: {expected}")
        print(f"fix: session.py set --model {expected}")
        return 1
    except (agentapi.ApiError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
