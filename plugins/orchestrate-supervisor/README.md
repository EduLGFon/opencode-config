# orchestrate-supervisor plugin

Model-callable supervision for orchestration tasks. Wraps
`skills/orchestrate/scripts/supervise.py`, so all logic (scope checks,
rate-limit detection, audit events) lives in one tested place.

## Tools

| Tool | What it does |
| --- | --- |
| `supervise_status` | Live state of the task's sessions and background jobs (with per-job age). Read-only. |
| `supervise_probe` | Detect live rate limits for the task's sessions. Optionally records them. Read-only unless `record` is true. |
| `supervise_orphans` | List running shell jobs whose owning session is idle (orphans) plus shells running past min-age in still-active sessions (suspects). Read-only by default; `cancel: true` stops task-owned orphans. |
| `supervise_cancel` | Interrupt one task session and cascade-cancel its running shell jobs. Scoped: the target must be recorded in the task manifest; ordinary sessions must also be inside the caller's session subtree, while pipeline root sessions are task-owned. Never deletes sessions. |

V2 plugin (`Plugin.define`, `ctx.tool.transform`, `{ content }` results,
`context.signal` cancellation). Requires opencode v2.4+ with
`experimental.full_codemode` for the native session+job+subagent interrupt.
The wrapper times out after 120s (matching the shell default); use `--unit`
for large tasks.

Every cancel passes the calling session as `--caller`, so a worker cannot stop
an ordinary session outside its own subtree. Sessions created by `pipeline.py`
are roots and are allowed through `pipeline_sessions` in the manifest.
`supervise.py` refuses anything else unless the human passes `--allow-foreign`
on the CLI.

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
