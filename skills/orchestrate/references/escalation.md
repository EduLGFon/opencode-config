# Escalation, stalls and caps

An attempt ends when a worker returns, a reviewer returns FAIL, a critic returns
FAIL, two risk reviewers disagree, a check fails twice, or a session is declared
stalled.
Escalate one dimension at a time.

`pipeline.py run-unit` applies the same caps automatically: 3 review rounds, 2
worker resumes and 2 stall retries per unit. The first fix keeps the model; the
second raises the variant or switches family when the variant is exhausted,
within the policy. A stalled session is interrupted, its task-owned jobs are
cancelled and the role retries within policy; rate-limited sessions follow the
cooldown/fallback path. It stops on BLOCKED, NO-OP, a conflict, a failed gate, a
rate limit with no allowed fallback, a missing report or an exhausted cap, and
returns the compact stop trail to the orchestrator/program runner.

## Model policies

`default` allows tiers 0-1 only. Tier 2 and tier 3 are used only after the owner
explicitly says to; the orchestrator never prompts for them. Each paid launch
needs a recorded owner approval (`task.py approve --scope "tier 2 <reason>"` or
`"tier 3 <reason>"`; tier 3 may also be requested via the `question` tool) before
the first paid launch. `tier2-only` is the owner-enabled task-wide policy: every
worker, utility, explore and reviewer runs on the tier-2 pool, and escalation
never leaves it. The matrix below is written for `default`; apply these
substitutions under `tier2-only`:

| `default` step | `tier2-only` step |
| --- | --- |
| free twin | another tier-2 family |
| next free tier | raise the variant, then another tier-2 family |
| tier 2 / tier 3 | BLOCKED; the owner decides whether to approve the tier or lift the policy |

Never leave the active policy to recover from a quota error, a missing model or a
failed attempt.

## Detector

Run `watch.py --task <slug>` at the start of every turn. It reads the manifest and
reports:

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | healthy | continue |
| 1 | overdue unit, rate limit, model fan-out, or budget >= warning threshold | probe live state (`supervise.py probe --record`), switch model within the policy or stagger |
| 2 | stalled unit or budget exceeded | interrupt the child, mark the unit blocked, stop spending, report |

The detector is read-only. It never changes a state and never stops a child;
`supervise.py status` shows live state, `supervise.py probe --record` confirms
rate limits from server logs and recent messages, and `supervise.py interrupt`
stops one recorded session. Record every rate limit you see with
`task.py rate-limit --task <slug> --unit <id> --error "<provider text>"`, so
`watch.py` cooldowns stay accurate. Rate-limit counts come from recorded call
errors; launching without recording blinds the next turn.

## Matrix

| Symptom | Action |
| --- | --- |
| timeout, network error | retry once, same model and variant; then free twin; then BLOCKED and report (no paid tier unless the owner explicitly says so). `tier2-only`: retry once, then another tier-2 family; never a free tier. |
| 429, quota error, rate limit, or a child stuck with no output | confirm live with `supervise.py probe --task <slug> --unit <id> --record`; treat the model as on cooldown for 10 minutes and do not launch it until `watch.py` clears it. Then switch to the free twin (`tasklib.free_twins`, see models.md) and resume the same session once the limit lifts; if the twin is also limited, BLOCKED and report. `tier2-only`: retry once after cooldown, then another tier-2 family; never a free tier. Record every hit with `task.py rate-limit`. |
| two or more active units share one model | stagger launches or move units to free twins; `watch.py` warns at 2 and `plan.py plan` warns per wave. Never run more than two active units on the same free model. |
| model unavailable or not found | refresh `references/models.md` from the `models` tool, use the free twin or next free tier, and update the reference. Never retry the dead ID and never move to a paid tier without a recorded owner approval. Under `tier2-only`, switch to another tier-2 family. |
| worker returns BLOCKED | read the reason. Bad brief or missing context: resume the same session with the missing facts. Environment or access problem: fix the environment or reassign, do not bump the model. A BLOCKED unit is never merged. |
| critic FAIL with blocker/major | under `required`, forward collected blockers/majors to the worker, commit a new SHA, re-run reviewers then critic; `advisory` (default) records follow-ups instead of blocking. |
| critic BLOCKED | independence or missing quest context failure: retry another family or fix the spec/context; never count as PASS. |
| worker returns NO-OP | confirm the objective is already satisfied, report it and discard the worktree. Never merge an empty commit. |
| shallow output, missed files, ignored constraints | resume same session, same model, one variant up |
| reviewer FAIL with blocker/major | resume same session with the findings and failing commands, one variant up. Do not send the whole diff back. |
| reviewer BLOCKED | independence or environment failure: relaunch with another family or fix access. Never count it as PASS. |
| risk reviewers disagree | treat the unit as FAIL. Reconcile only after both independent verdicts; do not merge on one PASS. |
| flaky check | rerun once. Green rerun: record flaky and continue. Fails twice: treat as a real failure. Never auto-pass a known failure. |
| emergent dependency | stop the unit, set `depends-on`, and run it in the next wave after the other unit merges. Do not let it edit the other unit's files. |
| ownership change needed | stop the unit, update owned paths in the ledger, re-check every other unit for overlap, then resume. If overlap is unavoidable, merge the units or re-plan. |
| shared contract change | stop every affected unit and re-plan. Do not let workers invent incompatible contracts. |
| still failing after the effort bump | `default`: BLOCKED and report (no paid tier unless the owner explicitly says so); under `tier2-only`, another tier-2 family, same session |
| no completion notice within the effort bound | supervisor/pipeline bounds the session: interrupt it, cancel task-owned jobs, retry within the 2-retry cap, then mark blocked and keep the worktree/branch for a fresh run. Never poll in a loop. |
| ambiguous requirement or design conflict | stop the unit and ask the owner with the `question` tool. Do not merge on green checks alone. |
| security, privacy, schema or public-contract risk | keep the unit delegated at high effort; require two independent reviewers from distinct families; auto-merge only on dual PASS and green checks. |
| post-merge check fails | revert the unit's merge with a new commit immediately to keep the target green, then report the unit. |
| 2 model switches or 2 resumes on one unit | stop and report blocked with the full trail. |
| 3 interrupts on one unit without progress | stop and report blocked; the unit needs a smaller scope or a different model, not another restart. |
| 3 units blocked for one cause, or a task budget cap | stop the task and report the budget trail. |

## Stalls

`watch.py` computes these bounds from the manifest's `started_at` timestamps and
the unit's effort. Use them as a guide, not a contract:

| Effort | Bound before treating the unit as stalled |
| --- | --- |
| low | 15 minutes |
| medium | 30 minutes |
| high / xhigh | 60 minutes |
| max | 90 minutes |

A slow child, a stuck child and a rate-limited child look identical from the
ledger. The pipeline/supervisor no longer waits for an orchestrator turn:
`supervision.wait_for_session` bounds each session by a soft no-progress window
plus a hard deadline, probes rate-limit messages, interrupts on stall and retries
within the 2-retry cap. `program.py run` supervises the child pipeline heartbeat
and kills the process group on a silent child; `watchdog.py` reaps stale leases
when an owner dies. For manual sessions, probe with `supervise.py status` and
`probe --record`; never wait by polling.

- Interrupt first: `supervise.py interrupt --task <slug> --unit <id> --reason "..."`.
  Interrupts are soft (a long tool call can finish first) and scoped to sessions
  recorded in the manifest and inside the caller's subtree. The interrupt now
  cascade-cancels the target session's running shell jobs and reports them as
  `cancelled_jobs`. Never delete a session: deletion cascades to all of its
  children. With `experimental.full_codemode` on,
  `tools.opencode.session.interrupt` stops a session, its background jobs and
  its subagents together (use it when subagents hang; the API interrupt only
  stops the session plus its shells).
- Check `supervise.py orphans --task <slug>` at every turn: a shell whose owning
  session is idle is an orphan, not evidence of work in progress. A shell that
  keeps running past `--min-age` inside a still-active session is a suspect
  (hung build/test in a stalled worker) and is listed separately. Cancel true
  orphans with `orphans --cancel` (task-owned only) or `cancel-job --job <id>`;
  never cancel a suspect blindly while its session may still be working. A
  backgrounded shell tool part reports `"running"` forever by design; only the
  live job list (with age in `status`) and the `<shell ... state="completed">`
  notice tell the truth.
- Keep the stalled worktree and its branch. Do not remove, rebase or merge them
  while the child may still be running.
- If the bounded retry cap is exhausted, mark the unit and branch blocked; never
  reuse them. Start a fresh worktree and branch for a manual retry with a smaller
  scope.
- Remove the old worktree only after the task ends or the session is known finished.
- A stalled session can still be resumed later if its work is salvageable. Use
  `session fork` via `opencode api` to salvage finished-but-unwritten work into a
  fresh session instead of redoing it.

Keep units small so a stall is cheap.

## Caps

A paid call is one subagent invocation or resume on a tier 2 or tier 3 model.
Free calls do not count. Paid implementation attempts and paid review calls have
separate budgets. Under `tier2-only` every call is paid, including explore and
utility; count those as paid auxiliary calls.

| Cap | Limit |
| --- | --- |
| resumes per unit | 2 |
| model switches per unit | 2 |
| review rounds per unit | 3, covering reviewer and critic rounds, including re-reviews after a rebase; a parallel risk round counts as one |
| stall retries per unit | 2; after that the unit blocks |
| concurrent subagent sessions | 8; queue further units in waves |
| paid implementation attempts per unit | 3 |
| paid implementation attempts per task | 6 |
| paid review calls per task | 12 |
| paid auxiliary calls per task (explore, utility) | 6, only under `tier2-only` |
| units blocked for one cause | 3 |

Whichever cap trips first stops the unit or task. Report it as blocked with the
model, variant, session ID and failing evidence for every attempt.

## Escalation rules

- Change one thing per attempt: variant or model, never both.
- Prefer a free twin before even asking to pay. Prefer a higher variant before a
  new family. A paid tier only with a recorded owner approval. Under `tier2-only`,
  skip the free twin and switch to the cheaper tier-2 family after the variant
  step.
- Never invent a variant. Models with no variants escalate by twin or tier.
- On a resume, send only the findings, the diff summary and the new acceptance
  criteria. Keep the same session so context survives.
- Keep reviewers independent: never let the implementer review its own unit, never
  let a reviewer edit or commit a fix to a finding, never pass the worker's
  conclusions into the reviewer brief, and never share one risk reviewer's findings
  with the other. On FAIL, resume the worker session; re-review the new SHA with a
  fresh independent reviewer.
- A review is only evidence when it names the reviewed SHA, the commands and the
  exit codes.
- Record owner approvals with their scope in the task header.
- Keep blocked worktrees until the report is written; they are the failure evidence.
  Remove them afterward, with force only after owner approval.

## Cost ledger

Record with `task.py call`; `task.py report` records the report call automatically.
Record for every call:

- task model policy (`default` or `tier2-only`)
- unit, attempt number, agent type
- provider/model#variant and tier
- free, paid implementation attempt, paid review call or paid auxiliary call, with
  the per-1M in/out price from `models.md`
- outcome: DONE, BLOCKED, NO-OP, PASS, FAIL, flaky, stalled

Summarize the ledger in the final report, including paid implementation attempts,
paid review calls and paid auxiliary calls separately. If a unit or the task
reaches a cap, report the spend before stopping.
