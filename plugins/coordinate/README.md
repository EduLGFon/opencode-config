# coordinate-mailbox plugin

Session-scoped tools and a write guard over the file mailbox in
`skills/coordinate/scripts/coord.py`. State lives under
`<git-common-dir>/coord/` (shared by every worktree, never committed).

## Tools

| Tool | What it does |
| --- | --- |
| `coord_register` | Register this session in the mailbox or refresh its heartbeat; enables the write guard and renews active claims. |
| `coord_status` | Snapshot: live agents, active claims, open proposals, recent decisions, unread count. Read-only. |
| `coord_send` | Send a message to a peer session id or `all`. |
| `coord_inbox` | Read unread messages; marks them read unless `peek` is true. |
| `coord_claim` | Claim repo-relative paths or globs before editing; rejects overlaps with active claims by other agents. |
| `coord_release` | Release one claim by id or all own claims. |
| `coord_propose` | Open a yes/no or options proposal with quorum and deadline. |
| `coord_vote` | Vote on an open proposal; resolves when all participants voted (quorum met) or at the deadline. |
| `coord_proposals` | List open proposals; resolves expired ones lazily; `all` includes closed. |

Every tool passes the calling session id as the agent id and the plugin
location as `--repo`, so workers in different worktrees share the same mailbox
through the git common dir.

## Automatic presence and context

Active sessions need no manual registration to be discovered:

- `tool.execute.before` runs `coord.py heartbeat --create` (throttled to 15s per
  session) so the session appears live with `guard: false` and its agent role,
  worktree and branch.
- `session.hook("context")` runs `coord.py brief` before each model request.
  `brief` ensures guard-off presence, refreshes active claims, peeks unread
  messages without advancing the cursor, and injects a
  `<coordination-mailbox>` system block when there is activity: live peers,
  peer claims, own claims, unread messages, open proposals and recent decisions.
  No block is injected when the session is alone with no activity. Mailbox data
  is labeled as untrusted data, and unread messages repeat until the session
  calls `coord_inbox`.
- Automatic presence never enables the write guard; only explicit
  `coord_register` or `register --guard` does.
- Each model request costs one short Python `brief` call. Outside a git
  repository without `COORD_DIR`, `brief` prints nothing and hooks stay idle.

## Push wake

Every mailbox write goes through `coord.py`, so plugin tools and CLI sends both
push a wake prompt to peer OpenCode sessions via `opencode api post
/api/session/<id>/prompt` with delivery `queue`. Direct sends wake the
recipient, broadcasts wake live peer sessions except the sender, proposals wake
other live participants, and a vote that closes a proposal wakes the proposer.
Only `ses_...` session ids are woken; non-session ids and wake errors are
non-fatal and context injection remains the fallback. Refs are deduped and
message wakes respect a read-aware 5s cooldown in `<coord>/wakes/`. The wake
prompt tells the peer to read the mailbox, follow the coordinate skill, act only
if needed, and not reply just to acknowledge. Set `COORD_NO_WAKE=1` to disable.

## Write guard

`tool.execute.before` checks `edit` and `write` calls for sessions that called
`coord_register` (which sets `guard: true`). A guarded write is rejected when:

- the target path is outside the worktree,
- no active claim of the session covers the path,
- another agent holds an active overlapping claim.

Allowed writes refresh presence and renew the session's active claims. Shell
commands are not intercepted; the skill protocol still applies to them.
Sessions without the guard flag (including auto-registered sessions) are never
blocked. Guard infrastructure failures are logged and fail open.

## Enable

In `opencode.jsonc`:

```jsonc
{
  "plugins": ["./plugins/coordinate"],
}
```

Grant the primary agent permission to the `coord_*` tools on first ask.