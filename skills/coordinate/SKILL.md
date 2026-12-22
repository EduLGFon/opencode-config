---
name: Coordinate
description: Coordinate multiple agents or orchestrators sharing one repository through a file mailbox: register presence, message peers, claim paths before editing, propose and vote with deadlines, and record decisions. Use when another agent or orchestrator may touch the same repo or its worktrees.
---

# Coordinate

Use when two or more agents or orchestrators may work in the same repository,
including separate worktrees. State lives under `<git-common-dir>/coord/`, so
every worktree shares it and nothing is committed. `COORD_DIR` overrides it.

Load `references/protocol.md` for semantics and failure rules, or
`references/tools.md` for the full CLI. The script is
`<skill-dir>/scripts/coord.py` (installed at
`~/.config/opencode/skills/coordinate/scripts/coord.py`). When the coordinate
plugin is enabled, prefer its `coord_*` tools; they bind the calling session id.

## Protocol

1. **Start.** `coord_register` (or `coord.py register --guard`) with task, role
   and summary. Read `coord_status` and `coord_inbox`. Peers are live while
   heartbeated within their ttl (default 300s); re-register each turn.
2. **Claim before editing.** `coord_claim` repo-relative paths or globs. It
   rejects overlap with another agent's active claim. One writer per path.
   Shared surfaces (public API, schema, `AGENTS.md`, `DECISIONS.md`) need a claim
   plus a proposal. Never edit a path held by another active claim.
3. **Talk.** `coord_send` to a peer session id or `all`, with the decision you
   need and why. Check `coord_inbox` at turn boundaries: before claiming paths,
   before merging, and when resumed on long work. Messages are advisory; durable
   shared facts belong in claims, proposals and decisions.
4. **Agree.** `coord_propose` for shared choices: yes/no, or two or more named
   options, quorum (default 1) and deadline (default 300s). `coord_vote` with
   `approve`, `object`, `abstain`, an option, or `abstain`. All participants
   voting with quorum met resolves early; otherwise resolution happens at the
   deadline on the next read or vote. Options need a strict leader; yes/no blocks
   on any objection; unmet quorum expires. Approved proposals append to the
   decision log; explicit tiebreaks use `coord.py record`. Read recent decisions
   before acting.
5. **Hand off.** Merge only after rebasing on the target; release claims
   (`coord_release`) and tell peers the commit SHA and outcome. `coord.py leave`
   releases all claims and removes presence when the session is done.

Never `sleep` or poll in a loop to wait for peers. End the turn, or let the next
tool/turn check the inbox. Every wait has a deadline and an escalation path.

## Write guard

`coord_register` enables the write guard for the session. Edit and write tool
calls outside this session's active claims, or overlapping another active claim,
fail with a message. Allowed writes refresh presence and claim leases. Shell
writes are not intercepted, and unregistered sessions or sessions without the
guard flag are never blocked. CLI sessions opt in with `register --guard`.