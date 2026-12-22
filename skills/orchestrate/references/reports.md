# Structured reports and model responses

Every worker, reviewer, critic, explore and utility session ends with a structured report.
The prose stays for humans; the JSON is the contract that the orchestrator,
manifest and gates parse. A report without the JSON block is incomplete evidence.

## Response envelope

The report is the **last thing** in the subagent response, in one fenced `json`
block. Do not split it across blocks and do not wrap it in another object.

```json
{
  "version": 1,
  "unit": "u1",
  "role": "worker",
  "status": "DONE",
  "sha": "def5678",
  "files": ["src/checkout/retry.ts"],
  "commands": [{"cmd": "npm test -- checkout", "exit": 0, "duration_s": 41.2}],
  "acceptance": [{"criterion": "retry test passes", "evidence": "1 passed", "pass": true}],
  "findings": [],
  "usage": {"tokens_in": 12000, "tokens_out": 2500},
  "model": "opencode-go/deepseek-v4.1-flash#max",
  "tier": 2,
  "family": "deepseek",
  "session": "ses_...",
  "notes": "short factual note",
  "next": "ready for review"
}
```

### Required fields

| Field | Worker | Reviewer | Explore / utility |
| --- | --- | --- | --- |
| `version` | 1 | 1 | 1 |
| `unit` | yes | yes | yes |
| `role` | yes | yes | yes |
| `status` | DONE, BLOCKED, NO-OP | reviewer: PASS, FAIL, BLOCKED; critic: PASS, FAIL, BLOCKED | DONE, BLOCKED, NO-OP |
| `sha` | HEAD SHA or null | reviewed SHA or null | null |
| `files` | yes | yes | yes |
| `commands` | at least 1, each with integer `exit` | reviewer at least 1; critic optional | optional |
| `acceptance` | at least 1, each with boolean `pass` and optional `method` (`test`, `manual`, `command`) | reviewer at least 1; critic optional | optional |
| `findings` | optional | required list | optional |
| `family` | optional | yes, verdict role's model family | optional |
| `usage` | optional | optional | optional |
| `model`, `tier` | recommended | recommended | recommended |

Findings use `blocker`, `major`, `minor` or `nit`; each needs `message` and should
carry `file` and `line` when possible. Critic findings may add an optional
`category` (objective, design, scope, risk, evidence, maintainability). A PASS
requires zero blockers and zero majors. Reviewer and critic FAIL require at least
one blocker or major. A DONE requires every command to exit 0 and every
acceptance item to pass. Manual evidence uses `method: "manual"` with concrete
steps and observed result; a skipped test is not behavior evidence.

### Status semantics

- Worker `DONE`: the objective is complete in the worktree. The orchestrator still
  verifies the SHA, scope and secret scan.
- Worker `BLOCKED`: missing context, environment or an unavoidable scope/contract
  conflict. Never commit a partial guess.
- Worker `NO-OP`: the objective was already satisfied; no diff is expected.
- Reviewer `PASS`: independent review with green commands and no blocker/major.
- Reviewer `FAIL`: at least one blocker or major finding; failing commands are
  included in the evidence.
- Reviewer `BLOCKED`: independence or environment failure. Never count as PASS.
- Critic `PASS`: quest intent/design review with no blocker or major. Critic
  `FAIL`: at least one concrete blocker or major; minor/nit are advisory.
  Critic `BLOCKED`: independence/context/environment failure; never PASS.

### Size budget

Keep the report compact. Full command logs belong in `evidence/`, not in chat.
Cap `minor` findings at 5 and `nit` findings at 5; blockers and majors are never
capped. Put long evidence in a file and reference its path.

## Pipeline ingestion

`pipeline.py` reads the session's last assistant message, extracts the final
```json block, injects real `usage` from `GET /api/session/{id}`, validates it,
and calls `tasklib.ingest_report`. The orchestrator never sees the report and does
not re-emit it. A missing or invalid report is a failed attempt; the pipeline
stops or resumes the worker instead of merging.

## Orchestrator ingestion

```text
python3 scripts/task.py report --task SLUG --file report.json
python3 scripts/task.py report --task SLUG --json '<inline json>'
```

Ingestion validates the schema, copies the report into `reports/`, records one
call with model/tier/tokens/cost, and advances the unit:

- worker DONE -> `review_ready`; BLOCKED -> `blocked`; NO-OP -> `noop`
- `usage.tokens_in` / `tokens_out` come from the session, not the child's guess;
  the pipeline also records `tokens_reasoning` and `cache_read`. `task.py usage`
  and the budget then reflect real spend.
- explore DONE -> `review_ready` when it wrote files, otherwise `noop`; BLOCKED -> `blocked`
- reviewer PASS -> `reviewing` until required independent families pass; then
  `reviewed_sha` is pinned and state becomes `critiquing` when critic policy is
  `required` or `advisory`, else `passed`
- reviewer FAIL -> `changes_requested`
- reviewer BLOCKED -> state unchanged, note appended
- critic PASS (independent, current SHA) -> `passed` when reviewers are complete
- critic FAIL -> `changes_requested` when policy is `required`; under `advisory`
  blockers/majors become follow-ups and state advances to `passed`
- critic BLOCKED -> state unchanged, note appended

The latest report per role is authoritative. A report for an older SHA never
counts toward a PASS. Critic verdicts also require the reviewed SHA and role
`critic`; both verdict roles are stored together in `unit.verdicts`. Each verdict
stores compact `findings` and `finding_counts`; `task.py status --json` includes
`roles` metrics with per-role calls/outcomes, findings by severity and category,
first PASS round, and critic novel versus duplicate findings; `task.py metrics`
aggregates roles and models across tasks.

## Independence

The verdict briefs name the implementer's model and family. A reviewer or critic
report whose `family` equals `implementer_family` is discarded; it cannot count
toward PASS. Risk units need two reviewer PASS verdicts from two distinct families
other than the implementer's. Reviewers do not share findings; disagreement is
FAIL. The critic must differ from the implementer and prefers a distinct reviewer
family; under `tier2-only` risk units it may share a reviewer family when the
three-family pool is exhausted.

Under `tier2-only`, reviewer families come from the tier-2 pool. Under `default`,
prefer a free different family; a tier-2 reviewer only after the owner has explicitly
said to use tier 2.

## Secrets

Reports, briefs and evidence never contain secrets, tokens,
credentials, customer data or `.env` content. Redact command output before storing
it. A secret-looking path or added line fails the gate; report the path and pattern
name, never the value.
