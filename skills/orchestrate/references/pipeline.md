# Deterministic pipeline

`pipeline.py` replaces the orchestrator's turn-by-turn bookkeeping with a state
machine. The orchestrator plans, writes the unit spec and handles exceptions; the
pipeline launches real server sessions, forwards review failures, runs the gates
and merges on PASS.

Use it for the mechanical loop. Use the manual `subagent` flow only for planning,
investigation and units the pipeline stops on.

## Why it saves tokens

- One orchestrator turn per unit, not one per worktree, brief, report, review and
  merge step.
- Briefs are files; the session prompt is two lines.
- Worker and reviewer reports stay in their own sessions. The pipeline extracts
  the last JSON block; the orchestrator never sees it.
- Root sessions do not send a `background-result` to the orchestrator, so a
  child finishing does not wake the parent.
- `GET /api/session/{id}` supplies real token and cost numbers, so the ledger is
  no longer all zeros.
- Reports stay in the session. The pipeline reads the last assistant text and
  extracts the final `json` block. It never asks a read-only reviewer to write a
  report file, and the orchestrator never re-emits the report.
- `--summary` prints one line per unit. Use it instead of `--json`, which dumps
  every check row and is for debugging only.

## Sessions

The pipeline creates root sessions through `agentapi.py`:

```text
POST /api/session                       agent, model, location={directory: worktree}
POST /api/session/{id}/prompt           brief path plus "reply with JSON report"
POST /api/experimental/session/{id}/wait  block until idle; no polling
GET  /api/session/{id}                  tokens, cost, model
POST /api/session/{id}/model            escalate variant or family
POST /api/session/{id}/interrupt        stop a stuck session
```

Every session ID is recorded:

- worker: `unit.session`
- reviewer: `unit.reviewer_sessions`
- all pipeline sessions: `unit.pipeline_sessions`

`supervise.py` treats a recorded pipeline session as task-owned even though it is
not in the caller's subtree. `pipeline_sessions` is the marker that allows the
interrupt without weakening the subtree rule for ordinary sessions.

## Flow

```text
run-unit
  ├─ worktree + branch from the target start SHA
  ├─ write <unit>.worker.md
  ├─ worker session → wait → extract report → tasklib.ingest_report
  │    DONE      → review
  │    BLOCKED   → stop, unit blocked
  │    NO-OP     → stop, unit noop
  ├─ review loop (required_reviews: 1 normal, 2 risk)
  │    PASS      → gate.py unit → integrate
  │    FAIL      → fix prompt to the same worker session (blockers, majors and
  │                failing commands only) → wait → re-review
  │    BLOCKED   → try another independent family
  └─ integrate.py
       premerge gate → serial lock → re-check target → rebase → range-diff
       → rerun acceptance → merge --no-ff → verify unit-only diff → smoke
```

## Commands

```text
pipeline.py run-unit --task SLUG --unit U [--resume] [--cleanup] [--summary|--json]
pipeline.py run-task --task SLUG [--max-concurrency N] [--resume] [--cleanup] [--summary|--json]
integrate.py --task SLUG --unit U [--dry-run] [--json]
```

`run-task` builds waves from `depends_on`: a unit starts only when every
dependency is `merged` or `noop`. Independent units run in a thread pool, capped
at 8 and at 2 free-tier units per model base. Integration is serialized by an
in-process lock, and `integrate.py` keeps the cross-orchestrator serial lock. One
pipeline per task holds `pipeline.lock`; a second exits 2. The result includes
`owner_ok` and the `gate.py owner` output.

State and events are written to `/tmp/opencode/orchestrate/<slug>/pipeline.json`
and `events.jsonl`. Reports and briefs stay in the task directory.

## Stop conditions

The pipeline stops and reports instead of guessing on:

- `BLOCKED` or `NO-OP`
- a merge conflict or a rebase patch change
- a failed gate, premerge check or post-merge smoke
- a missing or invalid structured report
- an unregistered model or a tier the policy does not allow
- a rate limit, quota error or API failure
- an exhausted review or resume cap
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
one.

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
5. Move to `run-task` after one clean unit.

## Limitations

- `POST /experimental/session/{id}/wait` is experimental. `agentapi.py` checks
  the session still exists and falls back to the `session.idle` event stream when
  the endpoint fails. No sleep or poll loop is used.
- Root sessions do not appear as `subagent` tool calls. Supervision uses the
  manifest session lists instead.
- A killed pipeline can leave a session running. Inspect with
  `supervise.py status`, interrupt it, then resume with `--resume`.
- The pipeline does not re-plan. Contract, ownership and dependency changes stop
  the unit and return control to the orchestrator.
