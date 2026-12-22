#!/usr/bin/env python3
"""File mailbox CLI for agents and orchestrators sharing a repository.

State lives under `<git-common-dir>/coord/` so every worktree shares it, or
under `COORD_DIR` when set. Standard library only.

Examples:
    coord.py register --agent ses_abc --task checkout --guard
    coord.py send --agent ses_abc --to ses_def --body "claiming src/api"
    coord.py inbox --agent ses_def
    coord.py claim --agent ses_abc --path src/api --task checkout
    coord.py propose --agent ses_abc --title "Use retry budget" --option A --option B
    coord.py status --agent ses_abc
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from coord_agents import (
    DEFAULT_AGENT_TTL,
    DEFAULT_CLAIM_TTL,
    list_agents,
    list_claims,
    claim_paths,
    guard_write,
    leave_agent,
    register_agent,
    release_claims,
    touch_agent,
)
from coord_brief import build_brief, render_brief
from coord_agreement import (
    DEFAULT_DEADLINE_S,
    cast_vote,
    create_proposal,
    list_decisions,
    list_proposals,
    record_decision,
)
from coord_messages import inbox, log_messages, send_message
from coord_wake import wake_for_message, wake_for_proposal, wake_for_resolution
from coord_store import (
    CoordError,
    find_root,
    now,
    resolve_root,
    validate_agent,
)

TAB = "  "


def emit_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def iso(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


def duration(seconds: int) -> str:
    if seconds < 0:
        return f"expired {-seconds}s ago"
    return f"in {seconds}s"


def one_line(value: Any) -> str:
    return " ".join(str(value).split())


def table(headers: list[str], rows: list[list[Any]]) -> str:
    cells = [[one_line(cell) for cell in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in cells:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = [TAB.join(header.ljust(widths[i]) for i, header in enumerate(headers)).rstrip()]
    for row in cells:
        lines.append(TAB.join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def print_wakes(wakes: list[dict[str, Any]]) -> None:
    for item in wakes:
        status = item.get("status")
        if status in ("not-session", "disabled"):
            continue
        line = f"wake {item.get('target')}: {status}"
        if status == "failed" and item.get("detail"):
            line += f" ({item['detail']})"
        print(line)


def pick_agent(args: argparse.Namespace) -> str:
    value = (
        getattr(args, "agent", None)
        or os.environ.get("COORD_AGENT")
        or os.environ.get("OPENCODE_SESSION_ID")
    )
    if not value:
        raise CoordError("pass --agent ID or set COORD_AGENT")
    return validate_agent(value)


def render_agents(agents: list[dict[str, Any]]) -> str:
    if not agents:
        return "no agents registered"
    rows = [
        [
            item.get("agent", "-"),
            "live" if item.get("live") else "stale",
            f"{item.get('age_s', 0)}s",
            item.get("task") or "-",
            item.get("branch") or "-",
            item.get("summary") or "-",
        ]
        for item in agents
    ]
    return table(["AGENT", "STATE", "AGE", "TASK", "BRANCH", "SUMMARY"], rows)


def render_claims(claims: list[dict[str, Any]]) -> str:
    if not claims:
        return "no active claims"
    rows = [
        [
            item.get("id", "-"),
            item.get("agent", "-"),
            "active" if not item.get("expired") else "expired",
            duration(int(item.get("expires_in_s", 0))),
            item.get("task") or "-",
            ", ".join(item.get("paths") or []),
            item.get("note") or "-",
        ]
        for item in claims
    ]
    return table(["CLAIM", "AGENT", "STATE", "EXPIRES", "TASK", "PATHS", "NOTE"], rows)


def render_messages(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for message in messages:
        topic = f" topic={message['topic']}" if message.get("topic") else ""
        reply = f" reply_to={message['reply_to']}" if message.get("reply_to") else ""
        lines.append(
            f"[{message.get('id', '?')}] {message.get('from', '?')} -> "
            f"{message.get('to', '?')}{topic}{reply} at {iso(int(message.get('ts', 0)))}"
        )
        lines.append(str(message.get("body", "")))
        lines.append("")
    return "\n".join(lines).rstrip() or "no messages"


def render_proposal(proposal: dict[str, Any]) -> str:
    lines = [
        f"{proposal.get('id')} [{proposal.get('status')}] {proposal.get('title')}",
        "  "
        + f"deadline {duration(int(proposal.get('deadline', 0)) - now())}, "
        + f"quorum {proposal.get('quorum')}, "
        + "participants " + (", ".join(proposal.get("participants") or []) or "-"),
    ]
    options = proposal.get("options") or []
    if options:
        lines.append("  options: " + " | ".join(options))
    votes = proposal.get("votes") or {}
    if votes:
        rendered = []
        for agent in sorted(votes):
            vote = votes[agent]
            text = f"{agent}={vote.get('choice')}"
            if vote.get("reason"):
                text += f" ({vote['reason']})"
            rendered.append(text)
        lines.append("  votes: " + "; ".join(rendered))
    else:
        lines.append("  votes: (none)")
    resolution = proposal.get("resolution")
    if resolution:
        tally = resolution.get("tally") or {}
        tally_text = ", ".join(f"{key}={tally[key]}" for key in sorted(tally)) or "-"
        lines.append(
            f"  result: {proposal.get('status')} choice={resolution.get('choice')} "
            f"tally={tally_text}"
        )
    if proposal.get("body"):
        lines.append("  body: " + str(proposal["body"]).replace("\n", " "))
    return "\n".join(lines)


def render_proposals(proposals: list[dict[str, Any]]) -> str:
    if not proposals:
        return "no open proposals"
    return "\n".join(render_proposal(item) for item in proposals)


def render_decisions(decisions: list[dict[str, Any]]) -> str:
    if not decisions:
        return "no decisions recorded"
    lines = []
    for decision in decisions:
        extras = []
        if decision.get("proposal"):
            extras.append(f"proposal={decision['proposal']}")
        if decision.get("ref"):
            extras.append(f"ref={decision['ref']}")
        if decision.get("topic"):
            extras.append(f"topic={decision['topic']}")
        suffix = f" ({', '.join(extras)})" if extras else ""
        lines.append(
            f"[{decision.get('id')}] {iso(int(decision.get('ts', 0)))} "
            f"{decision.get('text')}{suffix}"
        )
    return "\n".join(lines)


def cmd_register(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = register_agent(
        root,
        pick_agent(args),
        task=args.task,
        role=args.role,
        summary=args.summary,
        ttl=args.ttl,
        guard=True if args.guard else None,
        repo=args.repo,
    )
    if args.json:
        emit_json(record)
    else:
        flags = [f"ttl {record.get('ttl')}s"]
        if record.get("guard"):
            flags.append("guard=on")
        if record.get("task"):
            flags.append(f"task={record['task']}")
        if record.get("branch"):
            flags.append(f"branch={record['branch']}")
        print(f"registered {record['agent']} ({', '.join(flags)})")
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = touch_agent(
        root,
        pick_agent(args),
        ttl=args.ttl,
        role=args.role,
        create=args.create,
        repo=args.repo,
    )
    if args.json:
        emit_json(record)
    else:
        flags = [f"renewed {record.get('renewed_claims', 0)} claim(s)", f"ttl {record.get('ttl')}s"]
        if record.get("guard"):
            flags.append("guard=on")
        if record.get("role"):
            flags.append(f"role={record['role']}")
        print(f"heartbeat {record['agent']} ({', '.join(flags)})")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    root = find_root(args.repo)
    if root is None:
        if args.json:
            emit_json({})
        return 0
    snapshot = build_brief(root, pick_agent(args), role=args.role, repo=args.repo)
    if args.json:
        emit_json(snapshot)
    else:
        text = render_brief(snapshot)
        if text:
            print(text)
    return 0


def cmd_leave(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    agent = pick_agent(args)
    released = leave_agent(root, agent)
    if args.json:
        emit_json({"agent": agent, "released": released})
    else:
        print(f"left {agent} (released {len(released)} claim(s))")
    return 0


def cmd_who(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    agents = list_agents(root, include_all=args.all)
    if args.json:
        emit_json(agents)
    else:
        print(render_agents(agents))
    return 0


def read_body(args: argparse.Namespace) -> str:
    if args.body is not None:
        return args.body
    if sys.stdin.isatty():
        raise CoordError("--body is required (or pipe the body on stdin)")
    return sys.stdin.read()


def cmd_send(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = send_message(
        root,
        pick_agent(args),
        args.to,
        read_body(args),
        topic=args.topic,
        reply_to=args.reply_to,
    )
    # Wake is best effort: the message is already stored, so wake errors never fail send.
    try:
        wakes = wake_for_message(root, record["from"], record["to"], record["id"])
    except (CoordError, OSError) as error:
        wakes = [{"target": record["to"], "status": "failed", "detail": str(error)[:300]}]
    if args.json:
        emit_json(record)
    else:
        print(f"sent {record['id']} to {record['to']}")
        print_wakes(wakes)
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    result = inbox(root, pick_agent(args), peek=args.peek, limit=args.limit)
    if args.json:
        emit_json(result)
    elif not result["messages"]:
        print("no unread messages")
    else:
        print(render_messages(result["messages"]))
        if result["remaining"]:
            print(f"{result['remaining']} more unread; run inbox again")
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    messages = log_messages(root, limit=args.limit, topic=args.topic)
    if args.json:
        emit_json(messages)
    else:
        print(render_messages(messages))
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = claim_paths(
        root,
        pick_agent(args),
        args.path,
        task=args.task,
        note=args.note,
        ttl=args.ttl,
    )
    if args.json:
        emit_json(record)
    else:
        print(
            f"claimed {record['id']}: {', '.join(record['paths'])} "
            f"(expires in {record['ttl']}s)"
        )
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    released = release_claims(root, pick_agent(args), args.id)
    if args.json:
        emit_json({"released": released})
    else:
        print("released: " + (", ".join(released) if released else "none"))
    return 0


def cmd_claims(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    claims = list_claims(root, include_expired=args.all)
    if args.json:
        emit_json(claims)
    else:
        print(render_claims(claims))
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = create_proposal(
        root,
        pick_agent(args),
        args.title,
        body=args.body,
        options=args.option,
        quorum=args.quorum,
        deadline_s=args.deadline,
    )
    try:
        wakes = wake_for_proposal(root, record)
    except (CoordError, OSError) as error:
        wakes = [{"target": record["id"], "status": "failed", "detail": str(error)[:300]}]
    if args.json:
        emit_json(record)
    else:
        print(
            f"proposed {record['id']}: {record['title']} "
            f"(deadline in {record['deadline_s']}s, quorum {record['quorum']}, "
            f"participants {', '.join(record['participants'])})"
        )
        print_wakes(wakes)
    return 0


def cmd_vote(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    agent = pick_agent(args)
    proposal = cast_vote(
        root,
        agent,
        args.proposal_id,
        args.choice,
        reason=args.reason,
    )
    wakes: list[dict[str, Any]] = []
    if proposal.get("status") != "open":
        try:
            wakes = wake_for_resolution(root, proposal, agent)
        except (CoordError, OSError) as error:
            wakes = [{"target": proposal.get("from"), "status": "failed", "detail": str(error)[:300]}]
    if args.json:
        emit_json(proposal)
    else:
        line = f"voted {agent}={args.choice} on {proposal['id']}: status={proposal['status']}"
        resolution = proposal.get("resolution")
        if resolution:
            line += f" choice={resolution.get('choice')}"
        else:
            line += f" (deadline {duration(int(proposal.get('deadline', 0)) - now())})"
        print(line)
        print_wakes(wakes)
    return 0


def cmd_proposals(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    proposals = list_proposals(root, include_all=args.all)
    if args.json:
        emit_json(proposals)
    else:
        print(render_proposals(proposals))
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    record = record_decision(
        root,
        pick_agent(args),
        args.text,
        ref=args.ref,
        topic=args.topic,
    )
    if args.json:
        emit_json(record)
    else:
        print(f"recorded {record['id']}")
    return 0


def cmd_decisions(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    decisions = list_decisions(root, limit=args.limit)
    if args.json:
        emit_json(decisions)
    else:
        print(render_decisions(decisions))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = resolve_root(args.repo)
    agent = validate_agent(args.agent) if args.agent else None
    agents = list_agents(root, include_all=False)
    claims = list_claims(root, include_expired=False)
    proposals = list_proposals(root, include_all=False)
    decisions = list_decisions(root, limit=5)
    unread = None
    if agent:
        peeked = inbox(root, agent, peek=True)
        unread = len(peeked["messages"]) + int(peeked["remaining"])
    if args.json:
        emit_json(
            {
                "agents": agents,
                "claims": claims,
                "proposals": proposals,
                "decisions": decisions,
                "unread": unread,
            }
        )
        return 0
    print("AGENTS (live)")
    print(render_agents(agents))
    print("CLAIMS (active)")
    print(render_claims(claims))
    print("OPEN PROPOSALS")
    print(render_proposals(proposals))
    print("RECENT DECISIONS")
    print(render_decisions(decisions))
    if agent:
        print(f"UNREAD: {unread} (agent {agent})")
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    root = find_root(args.repo, create=False)
    if root is None:
        return 0
    denial = guard_write(root, args.agent, args.file, repo=args.repo)
    if denial:
        print(denial, file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coord.py",
        description="File mailbox for agents sharing a repository.",
    )
    parser.add_argument("--repo", help="repository directory (default: cwd)")
    sub = parser.add_subparsers(dest="command", required=True)

    repo_parent = argparse.ArgumentParser(add_help=False)
    repo_parent.add_argument("--repo", default=argparse.SUPPRESS)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=help_text, parents=[repo_parent])

    cmd = add("register", "register or refresh agent presence")
    cmd.add_argument("--agent")
    cmd.add_argument("--task")
    cmd.add_argument("--role")
    cmd.add_argument("--summary")
    cmd.add_argument("--ttl", type=int, default=DEFAULT_AGENT_TTL)
    cmd.add_argument("--guard", action="store_true", default=None)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_register)

    cmd = add("heartbeat", "refresh presence and renew active claims")
    cmd.add_argument("--agent")
    cmd.add_argument("--ttl", type=int)
    cmd.add_argument("--create", action="store_true", help="auto-register guard-off presence when missing")
    cmd.add_argument("--role")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_heartbeat)

    cmd = add("brief", "render compact mailbox context for a session (auto-registers presence)")
    cmd.add_argument("--agent")
    cmd.add_argument("--role")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_brief)

    cmd = add("leave", "release all claims and remove presence")
    cmd.add_argument("--agent")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_leave)

    cmd = add("who", "list agents")
    cmd.add_argument("--all", action="store_true")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_who)

    cmd = add("send", "send a message to an agent or all")
    cmd.add_argument("--agent")
    cmd.add_argument("--to", required=True)
    cmd.add_argument("--body")
    cmd.add_argument("--topic")
    cmd.add_argument("--reply-to")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_send)

    cmd = add("inbox", "read unread messages (marks them read unless --peek)")
    cmd.add_argument("--agent")
    cmd.add_argument("--peek", action="store_true")
    cmd.add_argument("--limit", type=int)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_inbox)

    cmd = add("log", "show recent messages")
    cmd.add_argument("--limit", type=int, default=20)
    cmd.add_argument("--topic")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_log)

    cmd = add("claim", "claim repo-relative paths before editing")
    cmd.add_argument("--agent")
    cmd.add_argument("--path", action="append", required=True)
    cmd.add_argument("--task")
    cmd.add_argument("--note")
    cmd.add_argument("--ttl", type=int, default=DEFAULT_CLAIM_TTL)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_claim)

    cmd = add("release", "release one claim or all own claims")
    cmd.add_argument("--agent")
    cmd.add_argument("--id")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_release)

    cmd = add("claims", "list path claims")
    cmd.add_argument("--all", action="store_true")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_claims)

    cmd = add("propose", "open a proposal for peers to vote on")
    cmd.add_argument("--agent")
    cmd.add_argument("--title", required=True)
    cmd.add_argument("--body")
    cmd.add_argument("--option", action="append", default=[])
    cmd.add_argument("--quorum", type=int, default=1)
    cmd.add_argument("--deadline", type=int, default=DEFAULT_DEADLINE_S)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_propose)

    cmd = add("vote", "vote on an open proposal")
    cmd.add_argument("--agent")
    cmd.add_argument("proposal_id")
    cmd.add_argument("--choice", required=True)
    cmd.add_argument("--reason")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_vote)

    cmd = add("proposals", "list proposals (resolves expired ones lazily)")
    cmd.add_argument("--all", action="store_true")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_proposals)

    cmd = add("record", "append a manual decision to the decision log")
    cmd.add_argument("--agent")
    cmd.add_argument("--text", required=True)
    cmd.add_argument("--ref")
    cmd.add_argument("--topic")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_record)

    cmd = add("decisions", "list the append-only decision log")
    cmd.add_argument("--limit", type=int)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_decisions)

    cmd = add("status", "snapshot of agents, claims, proposals, decisions, inbox")
    cmd.add_argument("--agent")
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=cmd_status)

    cmd = add("guard", "check whether a guarded agent may write a file")
    cmd.add_argument("--agent")
    cmd.add_argument("--file", required=True)
    cmd.set_defaults(func=cmd_guard)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CoordError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())