# Coordinate CLI reference

All commands are standard-library Python and write under `<git-common-dir>/coord/`
(shared by every worktree) or `COORD_DIR`. Nothing is written into the git
history. `--repo PATH` selects the repository when not using the current
directory; it works before or after the subcommand. `--json` prints structured
output. `--agent ID` defaults to `COORD_AGENT`, then `OPENCODE_SESSION_ID`.
Exit codes: 0 ok, 1 error or claim conflict with details on stderr.

Run:

```sh
python3 skills/coordinate/scripts/coord.py <command> [options]
```

## Presence

```text
register --agent ID [--task T] [--role R] [--summary S] [--ttl S] [--guard] [--json]
heartbeat --agent ID [--ttl S] [--create] [--role R] [--json]
leave --agent ID [--json]
who [--all] [--json]
```

- `register` creates or refreshes `agents/<id>.json`: host, pid, detected
  worktree and branch, task, role, summary, ttl (default 300s), guard flag.
  Omitted fields keep their previous values; `--guard` stays on once set.
- `heartbeat` refreshes presence and extends every active claim of the agent by
  its own ttl. It never resurrects expired claims. Without `--create` it fails
  when the agent is not registered. With `--create` it auto-registers a
  guard-off presence (used by plugin hooks), sets role only when the record has
  none, and preserves existing task, summary, guard and ttl unless `--ttl` is
  given.
- `leave` releases all claims and removes presence. The message cursor is kept.
- `who` lists live agents (age within ttl); `--all` includes stale records.

## Messages

```text
send --to AGENT|all [--body TEXT] [--topic T] [--reply-to MSG_ID] [--json]
inbox [--peek] [--limit N] [--json]
log [--limit N] [--topic T] [--json]
```

- `send` appends to `log.jsonl`; omit `--body` to read the body from stdin.
  Messages cap at 32768 chars. `all` is a broadcast. A direct send wakes the
  recipient when it is an OpenCode session id (`ses_...`); `all` wakes live
  session agents in the repo except the sender. Non-session ids and wake
  failures are non-fatal; the message stays in the log.
- `inbox` returns unread messages addressed to the agent or `all`, excluding
  its own messages, and advances `cursors/<id>.json` unless `--peek`. `--limit`
  leaves the remaining messages unread for the next call.
- `log` shows the recent message tail, optionally filtered by topic.

## Path claims

```text
claim --agent ID --path P [--path P ...] [--task T] [--note N] [--ttl S] [--json]
release --agent ID [--id CLAIM_ID] [--json]
claims [--all] [--json]
```

- Paths are repo-relative files, directories or globs (`*`, `?`, `[]`); a
  trailing `/` becomes `/**`. Absolute paths and `..` are rejected.
- `claim` fails with exit 1 when another agent holds an active (unexpired)
  overlapping claim. Own claims may overlap. Default ttl 900s; claims live in
  `claims/<claim_id>.json`.
- Overlap is conservative: literal paths conflict when one is a component
  prefix of the other; glob claims conflict when their static prefixes overlap
  unless the other side is a literal that clearly does not match. False
  conflicts mean coordinate or pick disjoint paths, never race.
- Expired claims stop blocking immediately; stale files are ignored until
  release or overwrite. `release` removes one own claim or all own claims.

## Proposals and votes

```text
propose --agent ID --title T [--body B] [--option O --option O ...]
        [--quorum N] [--deadline S] [--json]
vote --agent ID PROPOSAL_ID --choice C [--reason R] [--json]
proposals [--all] [--json]
record --agent ID --text T [--ref REF] [--topic T] [--json]
decisions [--limit N] [--json]
```

- `propose` stores participants as the live agents at creation plus the
  proposer. No options means yes/no. Options require at least two distinct
  names; `approve`, `object` and `abstain` are reserved. Defaults: quorum 1,
  deadline 300s.
- `vote` choices: `approve|object|abstain` for yes/no proposals, one of the
  options or `abstain` for options proposals. Re-voting while open replaces the
  agent's vote. Closed proposals reject votes.
- Resolution runs lazily when a proposal is created, voted on or read:
  - early when every participant has voted and quorum is met;
  - otherwise at `deadline` (epoch >= deadline).
  - Yes/no: any object blocks; otherwise approve count >= quorum approves, else
    expired.
  - Options: decisive votes >= quorum and one strict leader approves it; a tie
    blocks; unmet quorum expires. Abstentions count as participation, not
    quorum.
- Approved proposals append one decision entry to `decisions.jsonl` with id
  `d-...` and set `decision_id`; repeated evaluation never duplicates it.
  Blocked and expired proposals record status and resolution without a
  decision entry.
- `propose` wakes the other live participants (session ids only). A `vote` that
  closes the proposal wakes the proposer when the voter differs.
- `record` appends a manual decision (owner tiebreak, external choice) with an
  optional commit `--ref` or topic. `decisions` lists the append-only log.

## Wake-ups

`send`, `propose` and resolving `vote` push a short prompt into peer OpenCode
sessions via `opencode api post /api/session/<id>/prompt` with delivery
`queue`, so an idle peer starts a turn and a busy peer is triggered after its
current work. The wake prompt labels mailbox content as data, points to
`coord_inbox` / `coord_proposals` / `coord_vote`, and forbids bare
acknowledgements. Wake is best effort; failures are non-fatal and the next
injected context or inbox read still delivers the state.

- Only agent ids matching `ses_[A-Za-z0-9]+` are woken; custom ids are skipped.
- `wakes/<target>.json` stores the last wake ref, time, cursor and result.
  A duplicate ref is skipped; an unread message wake within the cooldown
  (default 5s) is skipped while the target has not advanced its cursor, and
  allowed again once the target reads or the cooldown passes.
- Environment: `COORD_NO_WAKE=1` disables push wake; `COORD_WAKE_COOLDOWN`
  seconds (default 5), `COORD_WAKE_TIMEOUT` seconds (default 15),
  `COORD_WAKE_DELIVERY` `queue` (default) or `steer`.

## Snapshot, brief and guard

```text
status [--agent ID] [--json]
brief [--agent ID] [--role R] [--json]
guard --agent ID --file PATH
```

- `status` returns live agents, active claims, open proposals (resolving expired
  ones), the latest five decisions, and unread count for `--agent`.
- `brief` is the context-injection helper used by the plugin context hook. It
  ensures guard-off presence (auto-registering if missing), refreshes active
  claims, peeks unread messages without advancing the cursor, and prints a
  compact `<coordination-mailbox>` block when peers, peer claims, unread
  messages, open proposals or recent decisions exist. It prints nothing when the
  session is alone with no activity, and exits 0 with no output outside a git
  repo without `COORD_DIR`. `--json` emits the raw snapshot for debugging.
- `guard` is the hook used by the coordinate plugin. Exit 0 allows the write
  (including when the session is unregistered or not guarded). For a guarded
  session, the path must resolve inside its worktree and be covered by an active
  own claim with no overlapping active claim held by another agent; an allowed
  write refreshes presence and renews active claims. Exit 1 prints the denial
  reason to stderr. It exits 0 outside a git repository without `COORD_DIR`.