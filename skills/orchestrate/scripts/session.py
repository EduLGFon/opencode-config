#!/usr/bin/env python3
"""Compare or fix the model variant pinned to the current OpenCode session.

A session keeps the model it started with. Editing agents/orchestrator.md does
not retune an open session, so a stale session can run at a more expensive
variant than the config says. Run this at session start.

Usage:
    session.py show
    session.py check [--agent orchestrator]
    session.py set --model provider/model#variant
    session.py context [--warn-tokens N] [--handoff-tokens N] [--limit-tokens N] [--json]

Context exit codes: 0 ok, 1 warn, 2 handoff, 3 limit, 4 usage or API error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import agentapi

ROOT = Path(__file__).resolve().parents[3]
AGENTS_DIR = ROOT / "agents"
CONTEXT_WARN_TOKENS = 120_000
CONTEXT_HANDOFF_TOKENS = 180_000
CONTEXT_LIMIT_TOKENS = 300_000
CONTEXT_EXIT = {"ok": 0, "warn": 1, "handoff": 2, "limit": 3}
CONTEXT_ACTIONS = {
    "warn": "plan handoff soon; trim work and prepare the handoff/context packet",
    "handoff": "handoff now: write the handoff/context packet and start a fresh session",
    "limit": "context limit exceeded: stop planning and hand off or reset the session now",
}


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


def _int_value(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _explicit_context_tokens(info: dict) -> int | None:
    for key in ("contextTokens", "context_tokens"):
        value = _int_value(info.get(key))
        if value is not None:
            return value
    context = info.get("context")
    if isinstance(context, dict):
        for key in ("tokens", "used", "usedTokens", "used_tokens"):
            value = _int_value(context.get(key))
            if value is not None:
                return value
    else:
        value = _int_value(context)
        if value is not None:
            return value
    for parent in ("tokens", "usage"):
        block = info.get(parent)
        if not isinstance(block, dict):
            continue
        for key in ("context", "contextTokens", "context_tokens"):
            value = _int_value(block.get(key))
            if value is not None:
                return value
    return None


def context_usage(
    info: dict,
    *,
    warn_tokens: int = CONTEXT_WARN_TOKENS,
    handoff_tokens: int = CONTEXT_HANDOFF_TOKENS,
    limit_tokens: int = CONTEXT_LIMIT_TOKENS,
) -> dict:
    if not (0 < warn_tokens < handoff_tokens < limit_tokens):
        raise ValueError("context thresholds must satisfy 0 < warn < handoff < limit")
    info = info if isinstance(info, dict) else {}
    explicit = _explicit_context_tokens(info)
    tokens = info.get("tokens") if isinstance(info.get("tokens"), dict) else {}
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    tokens_in = _int_value(tokens.get("input")) or 0
    tokens_out = _int_value(tokens.get("output")) or 0
    reasoning = _int_value(tokens.get("reasoning")) or 0
    cache_read = _int_value(cache.get("read")) or 0
    cache_write = _int_value(cache.get("write")) or 0
    if explicit is not None:
        used = explicit
        source = "server"
        approximate = False
    else:
        # The API may only expose cumulative session tokens, so this is an upper
        # bound on current context occupancy, not an exact live count.
        used = tokens_in + tokens_out + reasoning + cache_read + cache_write
        source = "cumulative_tokens"
        approximate = True
    if used >= limit_tokens:
        level = "limit"
    elif used >= handoff_tokens:
        level = "handoff"
    elif used >= warn_tokens:
        level = "warn"
    else:
        level = "ok"
    return {
        "used": used,
        "source": source,
        "approximate": approximate,
        "level": level,
        "warn_tokens": warn_tokens,
        "handoff_tokens": handoff_tokens,
        "limit_tokens": limit_tokens,
        "tokens": {
            "in": tokens_in,
            "out": tokens_out,
            "reasoning": reasoning,
            "cache_read": cache_read,
            "cache_write": cache_write,
        },
    }


def format_context(sid: str, report: dict) -> str:
    source = (
        "approximation from cumulative session tokens"
        if report["approximate"]
        else "server-reported context tokens"
    )
    lines = [
        f"{sid}: context {report['used']} tokens ({source})",
        f"thresholds: warn {report['warn_tokens']} handoff {report['handoff_tokens']} "
        f"limit {report['limit_tokens']}",
        f"level: {report['level']}",
    ]
    action = CONTEXT_ACTIONS.get(report["level"])
    if action:
        lines.append(f"action: {action}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("show", "check", "set", "context", "budget"))
    parser.add_argument("--session")
    parser.add_argument("--agent", default="orchestrator")
    parser.add_argument("--model")
    parser.add_argument(
        "--warn-tokens", "--warn", dest="warn_tokens", type=int,
        default=CONTEXT_WARN_TOKENS,
    )
    parser.add_argument(
        "--handoff-tokens", "--handoff", dest="handoff_tokens", type=int,
        default=CONTEXT_HANDOFF_TOKENS,
    )
    parser.add_argument(
        "--limit-tokens", "--limit", dest="limit_tokens", type=int,
        default=CONTEXT_LIMIT_TOKENS,
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    api = agentapi.AgentApi()
    try:
        sid = session_id(args.session)
        if args.command in ("context", "budget"):
            info = (
                api.session(sid)
                if callable(getattr(api, "session", None))
                else api.call("get", f"/api/session/{sid}")
            )
            report = context_usage(
                info,
                warn_tokens=args.warn_tokens,
                handoff_tokens=args.handoff_tokens,
                limit_tokens=args.limit_tokens,
            )
            if args.json:
                print(json.dumps({"session": sid, **report}, indent=2))
            else:
                print(format_context(sid, report))
            return CONTEXT_EXIT[report["level"]]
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
        return 4 if args.command in ("context", "budget") else 2


if __name__ == "__main__":
    sys.exit(main())
