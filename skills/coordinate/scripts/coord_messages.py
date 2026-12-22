#!/usr/bin/env python3
"""Append-only message log with per-agent read cursors."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from coord_store import (
    CoordError,
    MESSAGE_LIMIT,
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

LOG_NAME = "log.jsonl"


def _cursor_path(root: Path, agent: str) -> Path:
    return root / "cursors" / f"{agent}.json"


def send_message(
    root: Path,
    sender: str,
    recipient: str,
    body: str,
    *,
    topic: str | None = None,
    reply_to: str | None = None,
) -> dict[str, Any]:
    validate_agent(sender)
    if recipient != "all":
        validate_agent(recipient)
    text = (body or "").strip()
    if not text:
        raise CoordError("message body is empty")
    if len(text) > MESSAGE_LIMIT:
        raise CoordError(f"message body too long (max {MESSAGE_LIMIT} chars)")
    record = {
        "id": new_id("m"),
        "ts": now(),
        "from": sender,
        "to": recipient,
        "topic": validate_name(topic, "topic", 80),
        "body": text,
        "reply_to": validate_name(reply_to, "reply_to", 80),
    }
    with locked(root):
        append_jsonl(root / LOG_NAME, record)
    return record


def inbox(
    root: Path,
    agent: str,
    *,
    peek: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    validate_agent(agent)
    if limit is not None and int(limit) < 1:
        raise CoordError("limit must be >= 1")
    with locked(root):
        messages = read_jsonl(root / LOG_NAME)
        cursor_record = read_json(_cursor_path(root, agent)) or {}
        cursor = int(cursor_record.get("seq", 0))
        candidates: list[dict[str, Any]] = []
        for seq, message in enumerate(messages, start=1):
            if seq <= cursor:
                continue
            if message.get("from") == agent:
                continue
            if message.get("to") not in (agent, "all"):
                continue
            candidates.append({"seq": seq, **message})
        if limit is not None:
            shown = candidates[: int(limit)]
            remaining = len(candidates) - len(shown)
            advance = len(messages) if remaining == 0 else int(shown[-1]["seq"])
        else:
            shown = candidates
            remaining = 0
            advance = max(cursor, len(messages))
        if not peek and advance > cursor:
            write_json(
                _cursor_path(root, agent),
                {"agent": agent, "seq": advance, "updated_at": now()},
            )
            cursor = advance
        return {
            "agent": agent,
            "messages": shown,
            "remaining": remaining,
            "cursor": cursor,
        }


def log_messages(
    root: Path,
    *,
    limit: int = 20,
    topic: str | None = None,
) -> list[dict[str, Any]]:
    if int(limit) < 1:
        raise CoordError("limit must be >= 1")
    with locked(root):
        records = read_jsonl(root / LOG_NAME)
    if topic:
        records = [item for item in records if item.get("topic") == topic]
    return records[-int(limit) :]