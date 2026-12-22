# Program runner and supervision

A **program** is an ordered list of pre-planned quests over one target repository.
Normal execution has no orchestrator LLM in the loop: the supervisor process runs
each quest's task manifest and pipeline, enforces timeouts, writes deterministic
handoffs and stops with a compact card when something needs a fresh session.

## State layout

```text
/tmp/opencode/orchestrate/programs/<program>/
  program.json           ordered quests, target, policy, approvals, state
  program.lock           one runner per program
  stop-card.json         bounded exception card when a quest blocks or times out
  events.jsonl           append-only program audit log
  leases/                supervisor and child process leases
  quests/<qid>/handoff.json
  quests/<qid>/heartbeat
  quests/<qid>/run-N/    child stdout/stderr logs
```

Task manifests and worktrees stay under `/tmp/opencode/orchestrate/<task>/`.
Each quest's derived task slug is `<program>-<qid>`; `--task` can override it.

## Quest files

- `spec` (path to the structured quest spec): objective, constraints, non-goals,
  acceptance, contracts and risks referenced by critics and handoff. Required when
  the program policy has `critic: required`; see `references/quest-spec.md`.
- `plan`: a standard `plan.py` SPEC JSON. The runner overrides `task`,
  `target.repo`, `target.ref`, `target.start_sha`, `policy` and `critic`
  from the program and current target SHA. `--critic` defaults to `advisory`.

Plans are precomputed. If an earlier quest changes an assumed contract or path,
the runner stops on the gate/merge conflict instead of silently replanning. A
fresh orchestrator session resolves that quest from `program.py next`.

## Quest spec template

Every quest spec must use the six required sections in `references/quest-spec.md`
(Objective, Constraints, Non-goals, Acceptance, Contracts, Risks).
`program.py add-quest` validates the file when `--spec` is given and requires it
when `policy.critic` is `required`.

## Commands

```text
program.py init --program P --repo PATH --ref REF [--policy default|tier2-only] [--critic required|advisory|off] [--budget USD] [--start-sha SHA]
program.py add-quest --program P --id Q --plan PATH [--spec PATH] [--objective TEXT] [--depends-on Q]
program.py status --program P [--summary|--json]
program.py next --program P [--json]
program.py run --program P [--resume] [--continue-independent] [--max-concurrency N] [--cleanup] [--summary|--json]
program.py approve --program P --scope TEXT [--note TEXT]
program.py skip --program P --quest Q [--reason TEXT]
program.py cancel --program P --quest Q [--reason TEXT]
```

- Default run is sequential and fail-fast. A blocked quest stops the program;
  dependent quests are blocked. `--continue-independent` runs only quests whose
  dependencies are done.
- Quest N starts from the `final_sha` of the preceding done quest. A blocked
  quest's partial target SHA is recorded in its handoff but does not advance the
  base for later quests.
- `--resume` allows active/blocked quests with an existing task manifest. It does
  not delete worktrees or reset blocked units.
- Program approvals are copied into each quest's task manifest.
- `--cleanup` is passed through to `pipeline.py` so merged worktrees are trashed
  only when the task manifest records the `worktree cleanup` approval.
- `skip` and `cancel` mark a quest skipped or cancelled with a reason; they take
  `program.lock` non-blocking, reject an active runner or active quest, and return
  the program to `planned` when the last blocker is skipped and no blocked quest
  remains. Dependents of a skipped quest still block as `dependency not done`.
  `program.py status --summary` and `program.py next` print compact output for a
  fresh planning/exception session. Handoffs are generated deterministically from
  task manifests; no LLM summary is stored as truth.

## Supervisor and stall handling

`program.py run` owns a supervisor lease and spawns each quest's pipeline as a
child process group. `pipeline.py` records leases and heartbeats; each agent
session has a soft no-progress bound and a hard wall deadline in
`scripts/supervision.py`.

Action ladder:

1. Rate limit detected: record the error, mark cooldown, stop the session and
   switch model/family within the active policy.
2. True stall: interrupt the session, cancel its task-owned shell jobs, record a
   `stalled` call and bounded retry within policy (max 2 retries per unit).
3. Retry cap exhausted: mark the unit blocked, stop the quest, write the stop card
   and exit; the harness background notification wakes the launcher.
4. Pipeline child silent past `ORCHESTRATE_RUN_SOFT_SECONDS` (default 900) or past
   `ORCHESTRATE_QUEST_HARD_SECONDS` (default 14400): kill the whole child process
   group, clean up recorded task sessions/jobs, block active units, write the stop
   card.

`scripts/watchdog.py` is the single-instance backup daemon. It scans lease files
and acts only when the owner process is dead or its heartbeat is stale:

```text
watchdog.py scan [--root PATH] [--stale-seconds N] [--dry-run] [--json]
watchdog.py daemon [--root PATH] [--interval S]
```

It kills stale recorded process groups, interrupts stale recorded sessions,
cancels task-owned jobs, blocks the affected quest/program and records
`watchdog-events.jsonl`. It also scans active task manifests for recorded
sessions that have no fresh lease and are stale by unit age: when the server says
such a session is still live, it stops the session, cancels its task-owned jobs,
blocks the unit and records a `watchdog_stop` task event. If live state cannot be
read it fails closed and skips the unit. It never touches unrecorded processes or
sessions and never deletes sessions.

Optional systemd user unit: `systemd/opencode-orchestrate-watchdog.service`.
It is not installed or enabled automatically. Enable it explicitly with:

```sh
mkdir -p ~/.config/systemd/user
cp skills/orchestrate/systemd/opencode-orchestrate-watchdog.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now opencode-orchestrate-watchdog.service
```

## Stop card and handoff

The stop card is bounded: quest/task, reason, child exit/timeout, last log paths,
blocked units and cleanup result. Full logs and reports stay in task/quest dirs.

Handoff JSON contains: quest objective/spec, state, start/final SHA, per-unit
state/model/merged/reviewed SHAs/follow-ups, contracts, follow-ups and blocked
reason. The next quest's brief points at the previous handoff; it is not copied
into an orchestrator transcript.
