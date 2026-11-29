# orchestrate-supervisor plugin

Model-callable supervision for orchestration tasks. Wraps
`skills/orchestrate/scripts/supervise.py`, so all logic (scope checks,
rate-limit detection, audit events) lives in one tested place.

## Tools

| Tool | What it does |
| --- | --- |
| `supervise_status` | Live state of the task's sessions and background jobs. Read-only. |
| `supervise_probe` | Detect live rate limits for the task's sessions. Optionally records them. Read-only unless `record` is true. |
| `supervise_orphans` | List running shell jobs whose owning session is idle. Read-only by default; `cancel: true` stops task-owned orphans. |
| `supervise_cancel` | Interrupt one task session. Scoped: the target must be recorded in the task manifest **and** inside the caller's session subtree. Never deletes sessions. |

Every cancel passes the calling session as `--caller`, so a worker cannot stop
a session outside its own subtree. `supervise.py` refuses anything else unless
the human passes `--allow-foreign` on the CLI.

## Enable

In `opencode.jsonc`:

```jsonc
{
  "plugins": ["./plugins/orchestrate-supervisor"],
}
```

Or drop this directory under `.opencode/plugins/` of a project. Grant the
orchestrator permission to the three tools on first ask.

## Safety

- No session deletion (`DELETE /api/session` cascades to children and is never
  used here).
- No secret access. Outputs are session metadata, job lists and rate-limit
  evidence only.
- Every interrupt and cancel is recorded in the task manifest (`calls` with
  outcome `interrupted`, plus an `events.jsonl` entry).
