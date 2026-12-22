#!/usr/bin/env python3
"""Proposals, votes, deadlines and the append-only decision log."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from coord_store import (
    CoordError,
    append_jsonl,
    locked,
    new_id,
    now,
    read_json,
    read_jsonl,
    validate_agent,
    validate_name,
    write_json,
)

DECISIONS_NAME = "decisions.jsonl"
RESERVED_CHOICES = ("abstain", "approve", "object")
DEFAULT_DEADLINE_S = 300


def _proposal_path(root: Path, proposal_id: str) -> Path:
    return root / "proposals" / f"{proposal_id}.json"


def _live_participants(root: Path, proposer: str, ts: int) -> list[str]:
    peers = {proposer}
    for path in sorted((root / "agents").glob("*.json")):
        record = read_json(path)
        if not record:
            continue
        agent = record.get("agent")
        if not isinstance(agent, str):
            continue
        ttl = int(record.get("ttl", 300))
        if ts - int(record.get("updated_at", 0)) <= ttl:
            peers.add(agent)
    return sorted(peers)


def create_proposal(
    root: Path,
    proposer: str,
    title: str,
    *,
    body: str | None = None,
    options: list[str] | None = None,
    quorum: int = 1,
    deadline_s: int = DEFAULT_DEADLINE_S,
) -> dict[str, Any]:
    validate_agent(proposer)
    clean_title = validate_name(title, "title", 200)
    if not clean_title:
        raise CoordError("proposal title is required")
    clean_body = validate_name(body, "body", 4000)
    cleaned_options: list[str] = []
    for raw in options or []:
        option = validate_name(raw, "option", 80)
        if not option:
            raise CoordError("option cannot be empty")
        if option in RESERVED_CHOICES:
            raise CoordError(f"option name is reserved: {option}")
        if option not in cleaned_options:
            cleaned_options.append(option)
    if cleaned_options and len(cleaned_options) < 2:
        raise CoordError("an options proposal needs at least two distinct options")
    if int(quorum) < 1:
        raise CoordError("quorum must be >= 1")
    if int(deadline_s) < 1:
        raise CoordError("deadline must be >= 1 second")
    with locked(root):
        ts = now()
        record = {
            "id": new_id("p"),
            "from": proposer,
            "title": clean_title,
            "body": clean_body,
            "options": cleaned_options,
            "quorum": int(quorum),
            "deadline": ts + int(deadline_s),
            "deadline_s": int(deadline_s),
            "participants": _live_participants(root, proposer, ts),
            "created_at": ts,
            "status": "open",
            "votes": {},
            "resolution": None,
            "decision_id": None,
        }
        write_json(_proposal_path(root, record["id"]), record)
        return record


def _tally(proposal: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for vote in (proposal.get("votes") or {}).values():
        if isinstance(vote, dict):
            choice = vote.get("choice")
            if isinstance(choice, str):
                counts[choice] = counts.get(choice, 0) + 1
    return counts


def _record_decision_locked(
    root: Path,
    proposal: dict[str, Any],
    choice: str,
    ts: int,
) -> dict[str, Any]:
    title = str(proposal.get("title", ""))
    decision = {
        "id": new_id("d"),
        "ts": ts,
        "kind": "proposal",
        "proposal": proposal["id"],
        "title": title,
        "choice": choice,
        "text": title if choice == "approve" else f"{title} -> {choice}",
        "ref": None,
    }
    append_jsonl(root / DECISIONS_NAME, decision)
    proposal["decision_id"] = decision["id"]
    return decision


def _evaluate_locked(root: Path, proposal: dict[str, Any], ts: int) -> bool:
    if proposal.get("status") != "open":
        return False
    votes = proposal.get("votes")
    if not isinstance(votes, dict):
        votes = {}
    options = proposal.get("options") or []
    quorum = int(proposal.get("quorum", 1))
    participants = set(proposal.get("participants") or [])
    tally = _tally(proposal)
    decisive = sum(count for choice, count in tally.items() if choice != "abstain")
    quorum_met = decisive >= quorum
    all_voted = participants <= set(votes.keys())
    deadline_reached = ts >= int(proposal.get("deadline", 0))
    status: str | None = None
    choice: str | None = None
    if options:
        counts = {option: tally.get(option, 0) for option in options}
        top = max(counts.values()) if counts else 0
        leaders = [option for option, count in counts.items() if count == top and count > 0]
        if deadline_reached or (all_voted and quorum_met):
            if not quorum_met:
                status = "expired"
            elif len(leaders) == 1:
                status, choice = "approved", leaders[0]
            else:
                status = "blocked"
    else:
        approves = tally.get("approve", 0)
        objects = tally.get("object", 0)
        if deadline_reached or (all_voted and quorum_met):
            if objects > 0:
                status = "blocked"
            elif approves >= quorum:
                status, choice = "approved", "approve"
            elif deadline_reached:
                status = "expired"
    if status is None:
        return False
    proposal["status"] = status
    proposal["resolution"] = {"choice": choice, "decided_at": ts, "tally": tally}
    if status == "approved" and choice:
        _record_decision_locked(root, proposal, choice, ts)
    write_json(_proposal_path(root, proposal["id"]), proposal)
    return True


def cast_vote(
    root: Path,
    agent: str,
    proposal_id: str,
    choice: str,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    validate_agent(agent)
    clean_reason = validate_name(reason, "reason", 1000)
    with locked(root):
        ts = now()
        path = _proposal_path(root, proposal_id)
        proposal = read_json(path)
        if proposal is None:
            raise CoordError(f"proposal not found: {proposal_id}")
        _evaluate_locked(root, proposal, ts)
        if proposal.get("status") != "open":
            raise CoordError(f"proposal {proposal_id} is already {proposal['status']}")
        options = proposal.get("options") or []
        if options:
            if choice != "abstain" and choice not in options:
                raise CoordError(
                    f"choice must be one of {', '.join(options)} or abstain"
                )
        elif choice not in ("approve", "object", "abstain"):
            raise CoordError("choice must be approve, object or abstain")
        votes = proposal.get("votes")
        if not isinstance(votes, dict):
            votes = {}
            proposal["votes"] = votes
        votes[agent] = {"choice": choice, "reason": clean_reason, "ts": ts}
        changed = _evaluate_locked(root, proposal, ts)
        if not changed:
            write_json(path, proposal)
        return proposal


def list_proposals(root: Path, *, include_all: bool = False) -> list[dict[str, Any]]:
    with locked(root):
        ts = now()
        proposals: list[dict[str, Any]] = []
        for path in sorted((root / "proposals").glob("*.json")):
            proposal = read_json(path)
            if proposal is None:
                continue
            _evaluate_locked(root, proposal, ts)
            if include_all or proposal.get("status") == "open":
                proposals.append(proposal)
        proposals.sort(
            key=lambda item: (
                item.get("status") != "open",
                int(item.get("deadline", 0)),
                str(item.get("id", "")),
            )
        )
        return proposals


def record_decision(
    root: Path,
    agent: str,
    text: str,
    *,
    ref: str | None = None,
    topic: str | None = None,
) -> dict[str, Any]:
    validate_agent(agent)
    clean = validate_name(text, "text", 4000)
    if not clean:
        raise CoordError("decision text is required")
    with locked(root):
        record = {
            "id": new_id("d"),
            "ts": now(),
            "kind": "manual",
            "agent": agent,
            "text": clean,
            "ref": validate_name(ref, "ref", 120),
            "topic": validate_name(topic, "topic", 80),
        }
        append_jsonl(root / DECISIONS_NAME, record)
    return record


def list_decisions(root: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    if limit is not None and int(limit) < 1:
        raise CoordError("limit must be >= 1")
    with locked(root):
        decisions = read_jsonl(root / DECISIONS_NAME)
    if limit is not None:
        decisions = decisions[-int(limit) :]
    return decisions