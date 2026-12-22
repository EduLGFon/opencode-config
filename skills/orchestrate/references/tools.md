# Tool quick reference

All commands run from the skill directory. All tools are standard-library Python
and write task state under `/tmp/opencode/orchestrate/<slug>/`, never into the
product repository. `ORCHESTRATE_ROOT` overrides the root for tests.

## End-to-end flow

```text
session.py            session model variant matches the agent config
preflight.py          G0: environment, model catalog, other orchestrators
task.py init          create the v2 manifest (or use plan.py plan --write)
plan.py plan          validate units, build waves, estimate cost, warn on model fan-out
plan.py brief --out   write a self-contained worker/reviewer brief to a file
pipeline.py           drive worker, contract check, reviewers, critic, fixes, gates and merge in one background run
program.py            ordered pre-planned quests, handoff, supervisor and stop card
watchdog.py           backup reaper for stale leases, process groups and sessions
task.py report        ingest the structured report, record the call, advance state
watch.py              every turn: stalls, rate limits, fan-out, budget
supervise.py          live state: status, rate-limit probe, interrupt, job cancel
gate.py unit          G2: SHA, scope, secrets, reviewer PASS, critic PASS (when required), evidence
gate.py premerge      G3 read-only: clean target, serial lock
integrate.py          G3: premerge, rebase, range-diff, checks, merge, smoke
git merge             the orchestrator performs the merge (never the tools)
gate.py owner         G4: every unit terminal, spend and approvals complete
```

## `session.py` - session model drift

```text
session.py show
session.py check [--agent orchestrator]
session.py set --model provider/model#variant
session.py context [--warn-tokens N] [--handoff-tokens N] [--limit-tokens N] [--json]
```

`context` and its `budget` alias accept `--warn`/`--handoff`/`--limit` as short
forms of the threshold flags.

A session keeps the model and variant it started with. Editing an agent file does
not retune an open session, so a stale session can run at a higher effort than the
config says. `check` compares the current session with the agent frontmatter and
exits 1 on a mismatch; `set` applies the configured model.

`context` reports the planning/exception session context budget (defaults: warn
120000, handoff 180000, limit 300000) from server session tokens. If the API only
exposes cumulative tokens it labels the readout as approximate. Exit codes: 0 ok,
1 warn, 2 handoff, 3 limit, 4 context usage/API error. Write the handoff and start
a fresh session at the handoff threshold.

## `task.py` - manifest, reports

```text
task.py init --task SLUG --repo PATH --ref REF [--policy default|tier2-only] [--budget USD] \
  [--quest-id ID] [--quest-program P] [--quest-spec PATH] [--quest-objective TEXT]
task.py add-unit --task SLUG --id U --objective TEXT --owned PATH[,PATH] ...
task.py set-unit --task SLUG --id U [--state STATE] [--worker-sha SHA] [--session SES] ...
task.py target --task SLUG [--ref REF] [--start-sha SHA]
task.py call --task SLUG --role ROLE --tier 0-3 --outcome OUTCOME \
  [--tokens-in N] [--tokens-out N] [--tokens-reasoning N] [--cache-read N]
task.py rate-limit --task SLUG --unit U --error TEXT [--model M] [--tier N] [--role R] [--session SES]
task.py report --task SLUG --file REPORT.json
task.py status --task SLUG [--json]
task.py metrics [--task SLUG] [--json]
task.py usage --task SLUG [--json]
task.py check --task SLUG
task.py approve --task SLUG --scope TEXT [--note TEXT]
task.py path --task SLUG
```

- `report` validates the structured JSON, stores it, records a call, and advances
  the unit. See `references/reports.md`.
- `rate-limit` records one provider rate-limit error against a unit so `watch.py`
  cooldowns and fan-out stay accurate. Use it whenever a launch fails with 429,
  quota or `resource_exhausted`, and whenever `supervise.py probe` finds a live
  hit you handle by hand.
- `status` shows units, elapsed time, review and critic progress and spend;
  `--json` includes `roles` metrics for reviewer/critic rounds, findings and
  novel versus duplicate critic findings.
- `metrics` aggregates role and per-model metrics across all tasks under the
  orchestrate root, or for one `--task`.
- `usage` aggregates real tokens and cost per unit, role and model. The pipeline
  fills `tokens_in`/`tokens_out` from the server session; manual launches can
  still pass `--tokens-in`/`--tokens-out` to `task.py call`.
- `check` validates the manifest before G2/G4.
- Manifest schema and states: `references/manifest.md`.

## `program.py` - ordered quests, handoff, supervisor

```text
program.py init --program P --repo PATH --ref REF [--policy default|tier2-only] [--critic required|advisory|off] [--budget USD] [--start-sha SHA]
program.py add-quest --program P --id Q --plan PATH [--spec PATH] [--objective TEXT] [--depends-on Q]
# --spec is required when policy.critic is required; validated against references/quest-spec.md
program.py status --program P [--summary|--json]
program.py next --program P [--json]
program.py run --program P [--resume] [--continue-independent] [--max-concurrency N] [--cleanup] [--summary|--json]
program.py approve --program P --scope TEXT [--note TEXT]
program.py skip --program P --quest Q [--reason TEXT]
program.py cancel --program P --quest Q [--reason TEXT]
```

`run` executes quests sequentially in pre-planned order, each with derived task
slug `<program>-<qid>`, chains the target `start_sha` from the previous done
quest's `final_sha`, writes deterministic `handoff.json`, applies program
approvals to task manifests and stops fail-fast with a bounded `stop-card.json`.
It owns a supervisor lease and kills a silent pipeline child process group.
`--resume` continues active/blocked quests with an existing task manifest.
`--cleanup` passes through to `pipeline.py`; `skip` and `cancel` mark a quest
skipped or cancelled with a reason.
`next` prints the compact brief for a fresh exception/planning session. State
lives under `/tmp/opencode/orchestrate/programs/<program>/`. See
`references/program.md`.

## `watchdog.py` - backup stale-lease reaper

```text
watchdog.py scan [--root PATH] [--stale-seconds N] [--dry-run] [--json]
watchdog.py daemon [--root PATH] [--interval S]
```

Single-instance daemon/scan over lease files plus an active-manifest fallback.
Acts only when the owner process is dead or its heartbeat is stale: kills recorded
child process groups, interrupts recorded sessions, cancels task-owned jobs, blocks
the affected quest/program and appends `watchdog-events.jsonl`. For active task
units with stale recorded sessions and no fresh lease, it checks server liveness
and stops live sessions before blocking the unit. Never touches unrecorded
processes or sessions. Optional user unit:
`systemd/opencode-orchestrate-watchdog.service` (not auto-enabled).

## `watch.py` - T1 stall, rate-limit, fan-out and budget detector

```text
watch.py --task SLUG [--json] [--quiet] [--at ISO8601] [--rate-window MIN] [--budget-warn 0.8]
```

Read-only ledger detector. Run it at the start of every manual orchestrator
turn; autonomous stall handling is in `supervision.py`, `program.py run` and
`watchdog.py`. `--quiet` prints one line when healthy and the full status only
on attention; do not also run `task.py status`.

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | healthy | continue |
| 1 | overdue unit, rate limit, model fan-out, budget >= warn | probe live state (`supervise.py probe --record`), switch model within the policy or stagger |
| 2 | stalled unit or budget exceeded | interrupt the child, mark blocked, stop spending |

`watch.py` adds three checks over `task.py status`: stalls, per-model
rate-limit counts with 10-minute cooldowns, and fan-out (2 or more active units
on one model base). Suggestions name the exact recovery commands. They respect
the task policy: `default` uses the free twin and then asks the owner before any
paid tier (never auto-suggests tier 2/3); `tier2-only` stays in the tier-2 pool
and never falls back to free.

## `supervise.py` - live supervision (status, probe, interrupt, job cancel)

```text
supervise.py status --task SLUG [--unit U] [--json]
supervise.py probe --task SLUG [--unit U] [--json] [--record] [--log-lines N] [--log-window MIN]
supervise.py orphans --task SLUG [--all] [--json] [--min-age MIN] [--cancel] [--reason TEXT]
supervise.py interrupt --task SLUG (--unit U | --session SES) --reason TEXT [--caller SES]
supervise.py cancel-job --task SLUG --job ID [--caller SES]
```

`status` joins the manifest with the live server (`/api/session/active`,
per-session model and activity, background jobs) so a silent child becomes
visible. `probe` scans the server log and recent session messages for 429/quota
patterns per recorded session; exit 1 means a live rate limit was found,
`--record` writes it into the ledger. `orphans` lists running shell jobs whose
owning session is no longer active (default: task sessions only, jobs at least
5 minutes old); `--cancel` stops each orphan via the job API with an audit
event. `interrupt` stops one session and records an `interrupted` call plus an
audit event; `cancel-job` cancels one background job after verifying it belongs
to the task. Both refuse anything outside the task manifest and outside the
caller's session subtree unless `--allow-foreign`
is passed. Interrupts are soft (a long tool call can finish first) and never
delete sessions. The `orchestrate-supervisor` plugin exposes the same four
operations as model tools (`supervise_status`, `supervise_probe`,
`supervise_orphans`, `supervise_cancel`) with the caller wired in automatically.

Background shell caveat: since v2.3.1 a command that hits its foreground
timeout (default 120s, set `timeout` in milliseconds per call) is moved to the
background rather than killed. Its original tool part keeps `status: "running"`
even after the `<shell ... state="completed">` notice arrives (upstream #65438).
Never trust the tool part as evidence of completion: check live jobs with
`supervise.py status` (now shows per-job age), settle true orphans with
`supervise.py orphans --cancel` or `cancel-job`, and watch `suspects` for
shells that keep running past `--min-age` inside a still-active session (a hung
build/test in a stalled worker). `supervise.py interrupt` now cascade-cancels
the target session's running shell jobs (upstream #60107 workaround) and reports
them as `cancelled_jobs`. Prefer `timeout <seconds>` in commands and set the
shell `timeout` param for checks expected past 90s; never poll in a loop.

Pipe caveat (root cause of most "finished but still running" shells): never run
`cmd ... 2>&1 | tail -N` (or any `... | tail/head`). When `cmd` spawns child
processes (flutter, dart, node, pytest workers), those children inherit the
write end of the pipe, so `tail` keeps waiting for EOF after the main process
exits and the shell job stays "running" for minutes. Repro:
`(echo done; (sleep 5 &)) | tail -4` returns only after 5s. Fix: redirect to a
file and tail the file instead:
`cmd ... > /tmp/scratchpad/out.log 2>&1; tail -N /tmp/scratchpad/out.log`.
The file tail returns immediately. For suspect shells that already hang, use
`supervise.py orphans --cancel --cancel-suspects` (cancels shells still owned
by an active session) or `cancel-job`.
`experimental.full_codemode: true` enables the native
`tools.opencode.session.interrupt`, which stops a session, its background jobs
and its subagents together (stronger than the API interrupt when subagents hang).

## `integrate.py` - G3 one-shot merge

```text
integrate.py --task SLUG --unit U [--dry-run] [--json] [--check-timeout S]
```

Runs `gate.py premerge`, re-checks the clean target and reviewed SHA under the
serial lock, rebases the unit branch, requires `range-diff` to show `=`, reruns
the unit acceptance, merges with `--no-ff`, verifies the merge adds only the unit
diff, records `merged` and runs the post-merge smoke. A conflict aborts the
rebase and leaves the target untouched. A failed smoke reverts the merge and
records the unit blocked. It never resolves a conflict.

## `pipeline.py` - deterministic loop

```text
pipeline.py run-unit --task SLUG --unit U [--resume] [--cleanup] [--summary|--json]
pipeline.py run-task --task SLUG [--max-concurrency N] [--resume] [--cleanup] [--summary|--json]
```

Drives real server sessions through `agentapi.py`: worktree, brief, worker,
report ingest, worker contract checks, reviewers, critic (policy `advisory` by
default; `required` blocks), failure forwarding, gates and merge. Role selection
skips families cooling down from quota/rate-limit/usage-limit errors. Session waits are bounded by
`supervision.wait_for_session` with soft no-progress and hard deadlines; stalls
interrupt/cancel jobs and retry within policy (max 2 per unit). See
`references/pipeline.md` and `references/program.md`. Exit 0 when every unit is
merged, passed or no-op; 1 when a unit is blocked or failed; 2 on usage,
manifest or lock errors.

## `agentapi.py` - server API client

```text
POST /api/session                     create a root session (agent, model, location)
POST /api/session/{id}/prompt         run or resume
GET  /api/session/active             live session map
GET  /api/session/{id}/message        activity and rate-limit probes
GET  /api/experimental/job            task-owned shell jobs
POST /api/experimental/job/{id}/cancel cancel one job
GET  /api/session/{id}                real tokens, cost, outcome
POST /api/session/{id}/model          escalate variant or family
POST /api/session/{id}/interrupt      stop a stuck session
```

`agentapi.AgentApi.wait` polls bounded activity through
`supervision.wait_for_session`; it raises `SessionRateLimited` or
`SessionStalled` instead of blocking forever.

## `preflight.py` - G0

```text
preflight.py [--repo PATH] [--task SLUG] [--json] [--strict]
```

Checks git root, dirty tree (allowed), worktrees, existing `orch/*` branches,
instruction files, the model validator, disk space, Python version, and other
active manifests. It fails on owned-path overlap with another task and warns about
other active orchestrators. A non-git repo is a warning unless `--strict`, which
turns it into a failure and requires the owner decision.

## `gate.py` - G2 / G3 read-only / G4

```text
gate.py unit --task SLUG --unit UID [--json]
gate.py premerge --task SLUG --unit UID [--json]
gate.py owner --task SLUG [--json]
```

`unit` checks: manifest validity, unit state, worker DONE and reviewer PASS,
critic PASS when `policy.critic` is `required` (with report evidence and no
blocker/major; advisory critic reports validated structurally with warnings),
commit hygiene (global identity, no merge commits, no per-repo override),
report coverage (worker/reviewer files match diff, reviewer commands green,
acceptance criteria covered), SHA pinning (every revision is format-validated before a git call,
so option-like values are rejected), clean worktree, diff scope, empty diff,
secret paths and added-line tokens (redacted), independent reviewer families,
reviewer severity, command exit codes and acceptance evidence, tier2-only model
compliance, and
`default` paid-tier approval compliance (tier 2/3 need a recorded owner
approval). `premerge` checks
a clean target host and takes a non-blocking serial lock; it never merges.
`owner` checks G4 completeness.

The merge itself is always an explicit orchestrator git operation, followed by the
smoke test. A failed post-merge check reverts the merge with a new commit.

## `plan.py` and `brief.py` - T4

```text
plan.py plan SPEC.json [--json] [--write] [--force] [--max-concurrency 8] [--context PATH]
plan.py brief --task SLUG --unit UID --role worker|reviewer|critic|explore|utility \
  --out <task>/briefs/UID.ROLE.md \
  [--model MODEL#VARIANT] [--implementer-family FAMILY]
```

`plan` validates the unit graph, rejects cycles, unknown dependencies and overlapping
owned paths, packs topological waves under the concurrency cap, and estimates cost
from optional token estimates. `--write` creates the manifest and units; the default
is a dry run. `--context PATH` fills any unit that has no context with the shared
context packet path, so one explore pass covers the whole task. `brief` renders a
self-contained brief with the `pwd` assertion, owned paths, constraints, acceptance
and the structured report contract.

## `validate-models.py` - catalog check

```text
python3 scripts/validate-models.py [--strict]
```

Validates every model row against the live catalog, checks agent default
variants and rejects paid (tier 2/3) agent defaults, keeps model IDs out of
`SKILL.md`, and warns about stale dates and unlisted catalog models. Run it in
preflight and before any task that changes models.

## Exit codes and failure policy

- `0` success; `1` gate/attention failure; `2` usage error, stalled unit or
  budget exceeded.
- A check that cannot run is a failure, not a pass.
- Non-git target: preflight warns, and fails under `--strict`. Proceed only after
  the owner decision is recorded in `task.py approve`; use a content hash as the
  reviewed/merge identity and treat the git-specific `gate.py unit` checks as not
  applicable, with manual scope and secret checks instead.
- If the harness does not expose token usage, record 0 and state in the owner
  report that spend is understated. Never invent token counts.
- Never edit the manifest by hand to make a gate pass. Fix the evidence or mark the
  unit blocked.
- Never store secrets, tokens or customer data in a manifest, report or brief.

## Reliability notes (pipeline and task CLI)

- Session waits use `supervision.wait_for_session` (soft no-progress + hard deadline, activity from session/message/jobs); they raise typed stall/rate-limit errors instead of unbounded sleeps. Do not reintroduce unbounded `api/event` streams or `sleep` retry loops.
- Treat provider errors containing `unavailable`, `usage limit`, `quota`, `rate limit`, `429` or `resource_exhausted` as `ModelUnavailable` so worker, reviewer and utility launches fall back within the active model policy.
- Derive reviewer independence from the session model family (`tasklib.model_family(model)`), not from the family field an agent writes in its report.
- `task.py --acceptance` takes one shell command per flag and preserves commas. Use `task.py set-unit --acceptance CMD` to correct a command and `--owned PATH` to extend scope for a follow-up fix. Commands run at the repo root, so prefix app commands with `cd app && ...`.
- A DONE report must list only final passing commands. Do not include pre-fix diagnostic commands with exit 1 in `commands`; acceptance requires every listed command to exit 0.
- `pipeline.py` resumes `review_ready`, `reviewing`, `critiquing`, `changes_requested` and `passed` states without `--resume`; only `ready` and `running` with a live worker session need `--resume`.
- Validation and diff-scope checks ignore paths owned by terminal units, so post-merge follow-up fixes can touch a previously merged unit's files.
