# Performance: where orchestration time and tokens go

Design notes, not a runtime reference. Do not load this file during a task.
Estimates below are reasoned planning guidance, not measured telemetry. Grounding
cites the skill text that creates the cost.

## 1. Where time and tokens go

| Cost driver | Why it costs | Source |
| --- | --- | --- |
| Fresh context per unit | Every subagent re-reads files and re-discovers conventions | `briefs.md` "Every subagent starts with a fresh context" |
| Repeated contracts/context in briefs | Worker and reviewer briefs paste the same contracts, snippets and commands | `briefs.md` Worker/Reviewer brief templates |
| Reviewer full-repo reads | Reviewer "inspects the full diff" and runs all checks even for trivial units | `briefs.md` Reviewer brief; `verification.md` §6 |
| Verbose prose reports | Reports list files, commands, exit codes, acceptance, SHA, status, follow-ups | `briefs.md` Report; `SKILL.md` §8 |
| Eager variant bumps | Effort labels jump to max/xhigh before exhausting cheaper variants | `models.md` effort table; `escalation.md` matrix |
| Full review for low-risk units | Normal-risk units still get build/format/lint/test + one reviewer | `verification.md` §6; `models.md` risk table |
| Serial waves and integration | One unit at a time through rebase, checks, merge, smoke | `SKILL.md` §1, §7; `integration.md` §1 |
| Re-review after rebase | range-diff `!`/`-`/`+` forces a fresh review round | `integration.md` §3 |
| Supervisor watchdogs + bounded waits | Each quest child process group, session and shell job has leases, heartbeats and deadlines | `program.md`; `pipeline.md` |
| Repeated catalog loads | `references/models.md` refresh + `validate-models.py` per task | `models.md` refresh rules; `SKILL.md` §1.5 |
| Exploration per unit | One Explore brief per unit re-reads the same repo | `briefs.md` Explore brief; `SKILL.md` §1 |
| Large output reports in chat | Full logs pasted instead of summarized | `briefs.md` Report; `SKILL.md` §8 |
| Manual preflight failures | Repo root, dirty tree, commands, model catalog done by hand | `SKILL.md` §1 |

## 2. Ranked recommendations

| # | Recommendation | Change | Expected effect (estimate) | Effort | Risk |
| --- | --- | --- | --- | --- | --- |
| 1 | One explore pass writes a compact context packet; briefs point to it by path | `briefs.md` templates (Context field) + new `references/context.md` convention; `SKILL.md` §1.4 | Cuts repeated file reads across units | M | Low |
| 2 | Diff-only review for normal-risk units; full review only for risk classes | `verification.md` §6; `briefs.md` Reviewer brief | Fewer tokens per review | S | Medium (misclassification) |
| 3 | One reviewer for normal risk; two only for security/persistent-data/public-api | Already in `tasklib.RISK_REVIEWS`; enforce in `SKILL.md` §2 and `verification.md` | Halves review calls on normal units | S | Low |
| 4 | Free models for explore/utility/mechanical; paid only after recorded failure | `models.md` task-to-family; `SKILL.md` §3 | Keeps paid calls near zero early | S | Low |
| 5 | Avoid max/xhigh by default; bump variant before switching family | `models.md` effort labels; `escalation.md` matrix | Lower per-call tokens | S | Low |
| 6 | Merge tiny related units; keep units under ~400 changed lines | `SKILL.md` §1.6, §2 | Fewer sessions and merges | S | Medium (scope creep) |
| 7 | Serialize only shared files/resources/contracts | `SKILL.md` §2; `integration.md` | More parallelism, fewer waves | S | Low |
| 8 | Single explore pass for the whole task, not one per unit | `briefs.md` Explore brief; `SKILL.md` §1 | Removes N duplicate explorations | S | Low |
| 9 | Output budgets: report length caps; findings minors/nits <= 5 each | `briefs.md` Report handling; `verification.md` §6 | Smaller reports, less chat tokens | S | Low |
| 10 | Command evidence as summary; full logs as files in evidence dir | `briefs.md` Report; `verification.md` §4 | Less inline log text | S | Low |
| 11 | Skip re-review when range-diff shows `=` only | `integration.md` §3 | Avoids redundant review rounds | S | Medium |
| 12 | Bounded session waits, process-group timeouts and supervisor/watchdog leases | `supervision.py`, `program.py run`, `watchdog.py` | No unbounded hangs; earlier stall detection | M | Low |

## 3. Context packet design

One explore pass per task writes `/tmp/opencode/orchestrate/<task-slug>/context.md`
(also record its path in the manifest `context` field per unit). Every worker and
reviewer brief references it by path instead of pasting facts.

Belongs in the packet: exact build/format/lint/test commands; repo layout and
entry points; architecture and module boundaries; coding conventions and patterns;
contract files (API shape, schema, types, UX); owned-path map and overlap notes;
known hazards (flaky tests, slow checks, shared resources); resource-isolation
assignment template.

Does not belong: conversation history; secrets or `.env` contents; full file dumps;
per-unit diffs; large command logs; speculative recommendations.

Briefs should say `Context: read <path> sections 2-4; do not re-explore`.

## 4. Review-efficiency design

Reviewers receive the diff, changed-file list and targeted commands only; no full
repo re-read. Normal-risk units get a diff-only review (diff + owned paths + the
changed tests). Full review (build/format/lint/test + acceptance walkthrough) is
reserved for `security`, `persistent-data` and `public-api` risk classes. Keep one
reviewer for normal risk and two independent reviewers from distinct families for
the three risk classes; reviewers never share findings. Do not weaken the security
rule: risk units stay high effort with dual review and auto-merge only on dual
PASS. Use `tasklib.required_reviews` / `approved_review_families` to gate PASS.

## 5. Model and effort routing

- Exploration, large reads, summarization: free models (`longcat`, `nemotron`,
  `inkling`) at no variant.
- Utility/mechanical edits (commits, renames, formatting): `big-pickle`,
  `mimo-v2.6-flash-free`, `beam-contributor#low`.
- Implementation: free flash family first; escalate variant, then family, then free twin. A paid tier only with a recorded owner approval.
- Paid (tier 2/3) only after a recorded owner approval plus a recorded failure or
  when no free different-family reviewer exists.
- Avoid `max`/`xhigh` by default; raise the variant one step before switching
  families; prefer twin over new tier.
- Under `tier2-only`, every call is paid (explore and utility included); caps in
  `escalation.md` bind sooner, so report spend before stopping.

## 6. Batching and wave guidance

- Merge tiny related units before launch; one outcome per unit, but combine
  mechanical edits.
- Keep units under ~400 changed lines and ~10 files (`SKILL.md` §1.6).
- Serialize only on shared files, scarce check resources, or real dependencies.
- Run all independent units and reviews in one wave; queue overflow beyond 8
  concurrent sessions.
- One explore pass for the task; do not spawn an explorer per unit.

## 7. Output budgets

- Worker report: files, commands+exit codes, acceptance, HEAD SHA, status, open
  issues only.
- Reviewer findings: blockers and majors unlimited; minors <= 5; nits <= 5;
  out-of-scope items as follow-ups.
- Command evidence: summary (command, exit code, pass/fail, flake note); full logs
  written to `/tmp/opencode/orchestrate/<slug>/evidence/` and referenced by path.
- Final task report: ledger table + verdicts + conflicts + follow-ups; no pasted logs.

## 8. Task budget profile (planning estimates)

| Profile | Units | Max concurrent sessions | Worker+reviewer calls | Paid-call ceiling | Wall-clock target |
| --- | --- | --- | --- | --- | --- |
| Small | 1-3 | 4 | 2-6 | 0-2 | 1-2 h (estimate) |
| Medium | 4-8 | 8 | 8-16 | 3-6 | 3-6 h (estimate) |
| Large | 9-15 | 8 (queued waves) | 18-30 | 6-12 | 1-2 days (estimate) |

All figures are planning estimates, not measured facts.

## 9. Adopted quick wins

- [x] `task.py init` + `add-unit` to replace the hand-written ledger (`tasklib` manifest).
- [x] `task.py report` to ingest structured worker/reviewer reports instead of prose.
- [x] `task.py check` as the gate runner before G2/G4.
- [x] `context` field (path to the shared context packet) in units, briefs and `plan.py plan --context`.
- [x] `scripts/watch.py` (stall/rate-limit exit codes) plus `task.py status` each turn.
- [x] Cap findings in reviewer brief template (minors/nits <= 5).
- [x] Evidence directory for full logs; summaries in reports.
- [x] Single explore pass producing the context packet.
- [x] Diff-only review for normal-risk units; full suite for risk units.
- [x] Skip re-review when `range-diff` shows `=` only.
- [x] `supervise.py` live supervision: status, rate-limit probe with `--record`, scoped interrupt and job cancel.
- [x] `task.py rate-limit` ledger writes; per-model 10-minute cooldowns in `watch.py`.
- [x] Model fan-out guard: `plan.py` warns per wave, `watch.py` warns live, max two active units per free model.
- [x] `orchestrate-supervisor` plugin: `supervise_status/probe/cancel` model tools with caller-subtree scoping.
- [x] Session IDs recorded at launch and printed in briefs, so silent children stay addressable.
- [x] Orphan detection: `supervise.py orphans` finds shell jobs whose owning session is idle; `full_codemode` enables the native session+job+subagent interrupt.
- [x] File-pointer briefs and hidden child reports: `brief.py --out`, pipeline-extracted JSON, one-line orchestrator wake.
- [x] Deterministic `pipeline.py` loop with API root sessions, reviewer+critic flow, failure forwarding, caps and real usage capture.
- [x] Ordered pre-planned `program.py` runner with deterministic handoffs and stop cards, no LLM in the normal path.
- [x] Bounded session waits and process-group timeouts plus per-run supervisor and backup `watchdog.py` stale-lease reaper.
- [x] One-shot `integrate.py` for premerge, rebase, range-diff, merge and smoke.
- [x] `watch.py --quiet` and no duplicate `task.py status` per turn.
- [x] Read allowlist for the orchestrator; source, diff and screenshot reads go to explore/reviewer.

## 10. Do not do

- Do not skip reviews for risk units to save tokens.
- Do not share one risk reviewer's findings with the other.
- Do not merge without SHA pinning and range-diff `=`.
- Do not run parallel writers on the same file.
- Do not lower the tier for a security review to save money.
- Do not auto-pass a known failure because a rerun was green.
- Do not merge BLOCKED or NO-OP units.