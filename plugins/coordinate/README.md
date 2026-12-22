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

## Write guard

`tool.execute.before` checks `edit` and `write` calls for sessions that called
`coord_register` (which sets `guard: true`). A guarded write is rejected when:

- the target path is outside the worktree,
- no active claim of the session covers the path,
- another agent holds an active overlapping claim.

Allowed writes refresh presence and renew the session's active claims. Shell
commands are not intercepted; the skill protocol still applies to them.
Unregistered sessions and sessions without the guard flag are never blocked.
Guard infrastructure failures are logged and fail open.

## Enable

In `opencode.jsonc`:

```jsonc
{
  "plugins": ["./plugins/coordinate"],
}
```

Grant the primary agent permission to the `coord_*` tools on first ask.