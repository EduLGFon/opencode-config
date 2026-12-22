# Deterministic pipeline

`pipeline.py` replaces the orchestrator's turn-by-turn bookkeeping with a state
machine. The orchestrator plans, writes the unit spec and handles exceptions; the
pipeline launches real server sessions, forwards reviewer/critic failures, runs the
gates and merges on PASS. Ordered multi-quest work is driven by
`program.py`; see `references/program.md` for the pre-planned runner, handoffs and
supervision leases.

Use the pipeline for the mechanical loop. Use the manual `subagent` flow only for
planning, investigation and units the pipeline stops on.

## Why it saves tokens

- One orchestrator turn per unit or quest, not one per worktree, brief, report,
  review, critique and merge step.
- A pre-planned program has no orchestrator LLM in the normal path; a fresh
  session only handles a stopped quest with `program.py next` plus the stop card.
- Briefs are files; the session prompt is two lines.
- Worker, reviewer and critic reports stay in their own sessions. The pipeline
  extracts the last JSON block; the orchestrator never sees it.
- Root sessions do not send a `background-result` to the orchestrator, so a
  child finishing does not wake the parent.
- `GET /api/session/{id}` supplies real token and cost numbers, so the ledger is
  no longer all zeros.
- `--summary` prints one line per unit. Use it instead of `--json`, which dumps
  every check row and is for debugging only.

## Sessions

The pipeline creates root sessions through `agentapi.py`:

```text
POST /api/session                       agent, model, location={directory: worktree}
POST /api/session/{id}/prompt           brief path plus "reply with JSON report"
GET  /api/session/{id}                  tokens, cost, model, outcome
POST /api/session/{id}/model            escalate variant or family
POST /api/session/{id}/interrupt        stop a stuck session
GET  /api/experimental/job              task-owned shell jobs
POST /api/experimental/job/{id}/cancel  cancel one hung job
```

Session waits are bounded by `supervision.wait_for_session`: a soft no-progress
window (default 300s, `ORCHESTRATE_STALL_SOFT_SECONDS`) followed by a short grace
window, plus the unit effort hard deadline. Progress comes from server session,
message and job activity, not only elapsed time. There is no unbounded wait or
sleep fallback. Rate-limit evidence in session messages classifies a silent
session as rate-limited instead of stalled.

Every session ID is recorded:

- worker: `unit.session`
- reviewer: `unit.reviewer_sessions`
- critic: `unit.critic_sessions`
- all pipeline sessions: `unit.pipeline_sessions`

`supervise.py` treats a recorded pipeline session as task-owned even though it is
not in the caller's subtree. `pipeline_sessions` is the marker that allows the
interrupt without weakening the subtree rule for ordinary sessions.

## Flow

```text
run-unit
  ├─ worktree + branch from the target start SHA
  ├─ write <unit>.worker.md
  ├─ worker session -> bounded wait -> extract report -> tasklib.ingest_report
  │    DONE      -> worker contract check (clean tree, HEAD = reported SHA)
  │                 violation -> repair prompt to worker -> re-check
  │                 still violated -> block before any review call
  │    BLOCKED   -> stop, unit blocked
  │    NO-OP     -> stop, unit noop
  ├─ review loop (required_reviews: 1 normal, 2 risk)
  │    PASS      -> critic phase (policy required/advisory/off)
  │    FAIL      -> fix prompt to the same worker session (blockers, majors and
  │                failing commands only) -> wait -> re-review new SHA
  │    BLOCKED   -> try another independent family
  ├─ critic phase (advisory by default for new manifests; required blocks)
  │    PASS      -> gate.py unit -> integrate
  │    FAIL      -> required: fix prompt to worker -> new SHA -> reviewers re-PASS -> critic
  │                 advisory: blockers/majors recorded as follow-ups; merge continues
  │    BLOCKED   -> try another independent family; never PASS
  └─ integrate.py
       premerge gate -> serial lock -> re-check target -> rebase -> range-diff
       -> rerun acceptance -> merge --no-ff -> verify unit-only diff -> smoke
```

The critic runs only after all required reviewers PASS for the same SHA. It must
use a family different from the implementer's and prefers a family not used by
reviewers. Under `tier2-only` risk units the three-family pool can be exhausted by
implementer plus two reviewers; sharing a reviewer family is then allowed.
Critic PASS requires zero blocker/major findings; FAIL requires at least one.
Under `advisory` a FAIL does not block; operational failures (stall retries
exhausted, no independent family, missing report) still block. Role selection skips families whose recent calls hit quota, rate-limit,
usage-limit or unavailable errors; rate-limit cooldowns last 10 minutes and are
shared across tasks in `/tmp/opencode/orchestrate/rate-limits.json`.
Reviewers and critics share the review-round cap (3) and worker-resume cap (2).
`review_rounds`, `resume_calls` and `model_switches` are persisted in the unit so
restarts cannot reset caps. Consecutive FAIL reports sharing a blocking finding
record `repeat_failures`; the third raises and blocks the unit instead of looping.

## Stall handling

- A stalled session is interrupted, its task-owned shell jobs are cancelled, a
  `stalled` call is recorded, and the role retries within policy up to 2 retries
  per unit. Workers restart in a fresh session on the same worktree/branch and
  escalate on the second retry; reviewers/critics switch family.
- A stalled worker fix or resume is handled the same way while budget remains.
- A rate-limited worker fix or resume switches to the next allowed family within
  the active policy and retries in a fresh session; if no allowed fallback remains
  it stops instead of reusing the limited model.
- Scripts and acceptance checks run in their own process group with output files
  and a hard timeout; a timeout kills the whole group and never counts as PASS.
- `program.py run` supervises the pipeline child process group and heartbeat. A
  silent child is killed, task sessions/jobs are cleaned up, active units marked
  blocked and a stop card written.
- `watchdog.py` is the backup reaper for stale leases when a supervisor dies.

## Commands

```text
pipeline.py run-unit --task SLUG --unit U [--resume] [--cleanup] [--summary|--json]
pipeline.py run-task --task SLUG [--max-concurrency N] [--resume] [--cleanup] [--summary|--json]
integrate.py --task SLUG --unit U [--dry-run] [--json]
program.py run --program P [--resume] [--summary|--json]
```

`run-task` builds waves from `depends_on`: a unit starts only when every
dependency is `merged` or `noop`. Independent units run in a thread pool, capped
at 8 and at 2 free-tier units per model base. Integration is serialized by an
in-process lock, and `integrate.py` keeps the cross-orchestrator serial lock. One
pipeline per task holds `pipeline.lock`; a second exits 2. The result includes
`owner_ok` and the `gate.py owner` output.

State and events are written to `/tmp/opencode/orchestrate/<slug>/pipeline.json`
and `events.jsonl`. Leases live under `<slug>/leases/`. Reports and briefs stay
in the task directory.

## Stop conditions

The pipeline stops and reports instead of guessing on:

- `BLOCKED` or `NO-OP`
- a merge conflict or a rebase patch change
- a failed gate, premerge check or post-merge smoke
- a missing or invalid structured report
- an unregistered model or a tier the policy does not allow
- a rate limit, quota error or API failure after policy fallbacks
- an exhausted review, resume or stall-retry cap
- an active session from a previous run without `--resume`

A post-merge smoke failure is reverted immediately and the unit is marked
`blocked`. An unavailable model is recorded and the pipeline tries the next
family within the active policy, for both workers and reviewers; it blocks only
when no allowed family is left.

## Caps

`run-unit` allows at most 3 review rounds and 2 worker resumes: 2 fixes.
The first fix keeps the same model; the second raises the variant, or switches
family when the variant is exhausted, within the active policy. A tier 2/3
launch still requires a recorded owner approval; the pipeline never prompts for
one. Stall retries are capped separately at 2 per unit.

## Safety rules

- The pipeline never edits product files, resolves conflicts, pushes, deploys or
  runs migrations. Workers own the diff; the pipeline owns git merge/revert.
- `gate.py unit` and `gate.py premerge` remain mandatory and fail closed.
- The merge verifies the reviewed tip is an ancestor and that the merge adds only
  the unit diff. A mismatch is reverted.
- Only the target's own branch is merged. The target must be clean and checked
  out on the configured ref.
- Commits use the global git identity. The pipeline never sets a per-repo
  identity or author override.
- Blocked worktrees are kept for the report. A merged worktree is moved to
  `<task>/trash/` only with `--cleanup` and a recorded
  `task.py approve --scope "worktree cleanup"`. Without the approval the
  pipeline records `cleanup_skipped` and leaves the worktree in place.

## Rollout

1. Plan and create the manifest with `plan.py plan SPEC.json --write`.
2. Run `pipeline.py run-unit --task SLUG --unit U` on one low-risk unit.
3. Inspect `pipeline.json`, the report files and `gate.py unit`.
4. Use `integrate.py --dry-run` before the first real merge if the target is new.
5. Move to `run-task` after one clean unit, or to `program.py` for several
   pre-planned quests.

## Limitations

- Root sessions do not appear as `subagent` tool calls. Supervision uses the
  manifest session lists instead.
- A killed pipeline can leave a session running until the supervisor or
  `watchdog.py` reaps its stale lease or a human inspects with
  `supervise.py status`.
- The pipeline does not re-plan. Contract, ownership and dependency changes stop
  the unit and return control to the orchestrator.
- Pre-planned quest plans can become stale after earlier quests merge; the
  program runner stops on the conflict instead of guessing.
