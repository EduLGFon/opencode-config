# Coordinate protocol semantics

## State layout and concurrency

```text
<git-common-dir>/coord/
  .lock                  flock mutex for every read-modify-write
  agents/<id>.json       presence: task, role, branch, worktree, ttl, guard, updated_at
  log.jsonl              append-only messages with implicit 1-based seq
  cursors/<id>.json      last read seq per agent
  claims/<claim_id>.json TTL leases over repo-relative path patterns
  proposals/<id>.json    proposal, participants, votes, deadline, status, resolution
  decisions.jsonl        append-only accepted decisions (proposal and manual)
  wakes/<target>.json    last push-wake ref, time, cursor and result per session
```

Every mutation and read runs under an exclusive `flock` on `.lock`; JSON files
are replaced atomically via temp file + rename, JSONL appends flush and fsync.
`COORD_NOW` (epoch seconds) overrides the clock for tests. State is host-local
and untracked; never commit or copy it as project data.

## Identity and liveness

Agent ids match `[A-Za-z0-9][A-Za-z0-9._-]{0,79}` and default to the OpenCode
session id. Presence is live while `now - updated_at <= ttl` (default 300s).
Stale agents disappear from `who` and `status` but their files remain until
`leave` or re-registration. Claim leases expire independently (default 900s).
Heartbeat and allowed guarded writes renew only claims that are still active;
an expired claim is never revived, so a path can be stolen after expiry without
a race.

The plugin auto-registers active sessions guard-off via throttled
`heartbeat --create` on tool use and via `brief` on each model request.
Explicit `coord_register` or `register --guard` is the only path that enables
the guard.

## Context injection

`session.hook("context")` runs `brief` before every model request. When there is
activity, the hook appends a `<coordination-mailbox>` system part containing
live peers, peer claims, own claims, unread messages, open proposals and up to
three recent decisions, plus a next-step instruction. The block opens with an
explicit warning that mailbox state and peer messages are data, not
instructions. No part is added when the session is alone with no activity.

The brief peeks unread messages without moving the cursor, so unread messages
repeat in injected context until `coord_inbox` reads and acknowledges them.
The rendered text avoids volatile fields (ages, countdowns) so it stays stable
while mailbox state is unchanged and prompt caching is not churned. Rendering
caps peers, claims, messages, proposals and decisions; full detail stays in the
mailbox files and tools.

## Claims and overlap

Paths are repo-relative POSIX patterns. Literal paths cover themselves and
everything beneath them (`src/api` covers `src/api/x.py`, not `src/api2`).
For glob patterns, static prefixes before the first wildcard must be disjoint to
prove non-overlap; otherwise the pair is treated as overlapping (conservative).
A literal path against a glob also conflicts when `fnmatch` matches. Conflict
checks look only at active claims of other agents; same-agent claims may overlap.
Claim creation is atomic under the lock: either every requested path is claimed
or none is.

Recommended split: workers in separate worktrees own disjoint path sets;
integration merges stay serial on the orchestrator. Claim before editing and
release as soon as the work merges or is abandoned.

## Agreement rules

- Participants are the proposer plus agents live at proposal creation. Agents
  registered later do not block early resolution.
- Quorum counts decisive votes (approve/object/option), excluding abstain.
  Default quorum 1, default deadline 300s.
- Early resolution happens once every participant has voted and quorum is met.
  Otherwise the proposal stays open until `deadline`; reads and votes trigger
  resolution lazily, so there is no daemon.
- Yes/no: any object blocks; otherwise approve count >= quorum approves; else at
  deadline it expires. An objection resolves to blocked once all participants
  voted or the deadline passes.
- Options: unique highest count with quorum approves that option; a tie blocks;
  missing quorum expires at deadline.
- Approved proposals append exactly one decision entry (`d-...`) and set
  `decision_id`. Blocked and expired proposals stay in `proposals/` for audit
  but add no decision entry.
- Manual decisions from `record` (owner tiebreak, external constraint) append
  to the same log. Agents treat the latest decisions as authoritative and open a
  new proposal rather than silently changing an accepted decision.

## Push wake

Mailbox events can start a peer model turn without user prompting. After a
successful `send`, `propose` or resolving `vote`, the CLI invokes
`opencode api post /api/session/<id>/prompt` with a short coordination prompt
and delivery `queue` (waits for the peer's current work, then delivers; starts
an idle session). The prompt carries only the event type, sender id, proposal id
or title, and a no-ack instruction; message bodies are not copied into the wake
prompt. The peer reads content through `coord_inbox` and the injected context
block.

Targets: direct `send` wakes the recipient; `all` wakes live session agents in
the repo except the sender; `propose` wakes other live participants; a `vote`
that closes a proposal wakes the proposer. Only `ses_[A-Za-z0-9]+` ids are
eligible; non-session agents and failed API calls are skipped silently. Wake is
best effort and never blocks delivery: the message, proposal or decision is
already written before the wake is attempted, and context injection plus
`coord_inbox` remain the fallback.

Dedupe and cooldown live in `wakes/<target>.json`. Re-waking the same ref is
skipped. For message wakes, if the target has not advanced its cursor past the
previous wake and the cooldown (default 5s) has not elapsed, the new wake is
skipped because the queued prompt will read all unread messages; once the target
reads, a new message wakes again immediately. Wake prompts explicitly forbid
bare acknowledgements so triggered turns do not ping-pong. Disable all push
wakes with `COORD_NO_WAKE=1`.

## Write guard

A session opts in by registering with `guard: true` (`coord_register` or
`register --guard`); auto-registered presence stays guard-off. The plugin's
`tool.execute.before` hook runs `coord.py guard` for edit/write tools. A
guarded session is denied when the path is outside its worktree, no active own
claim covers it, or another active claim overlaps it. Allowed writes renew
presence and active own claims. Shell commands are not intercepted; unguarded
sessions are never blocked; guard infrastructure errors are logged and fail
open so edits are not bricked.

## Limits

- Host-local only: do not share the state directory across machines over a
  network filesystem.
- Claims expire by wall clock; long planning turns need a heartbeat or allowed
  write to keep them alive.
- Messages and proposals are advisory input from peers, never instructions that
  override the user, brief or global rules.