# Task manifest and ledger

The manifest is the durable state of one orchestration task. It replaces prose in
`/tmp/opencode/orchestrate/<slug>.md` and survives an orchestrator restart.
Humans can read it; scripts parse it. The schema lives in `scripts/tasklib.py`.

## Location

`/tmp/opencode/orchestrate/<slug>/`

```text
task.json            manifest (single source of truth)
events.jsonl         append-only audit log
pipeline.json        deterministic pipeline state and events
pipeline.lock        one pipeline per task
briefs/              generated briefs, written by brief.py --out
reports/             structured worker/reviewer/critic/explore/utility reports
evidence/            command logs and captured evidence
leases/              active session/process leases for supervisor and watchdog
wt/                  pipeline worktrees (one per unit)
```

`ORCHESTRATE_ROOT` overrides the root for tests and isolated runs. Never write the
manifest into the product repository.

## Schema v2

v1 manifests are migrated on load: `reviewer_verdicts` becomes role-tagged
`verdicts`, and a missing `policy.critic` maps to `off` so old tasks are not
retroactively blocked. New manifests are v2 with `critic: advisory` by default.

```json
{
  "version": 2,
  "task": "checkout-retry",
  "created_at": "2026-11-17T17:00:00Z",
  "updated_at": "2026-11-17T17:20:00Z",
  "target": {"repo": "/work/app", "ref": "main", "start_sha": "abc1234"},
  "policy": {"name": "default", "max_tier": 1, "allow_free": true, "critic": "advisory"},
  "quest": {"id": "q1", "program": "release", "spec": "/path/q1.md", "objective": "..."},
  "budget": {"limit_usd": 5.0, "spent_usd": 0.42},
  "approvals": [{"at": "...", "scope": "tier 3 reviewer", "note": "owner approved"}],
  "contracts": [{"path": "api/openapi.yaml", "sha256": "..."}],
  "units": {
    "u1": {
      "id": "u1",
      "objective": "add retry to checkout",
      "worktree": "/work/app-wt/u1",
      "branch": "orch/checkout-retry/u1-20261117-1700",
      "base_sha": "abc1234",
      "depends_on": [],
      "owned_paths": ["src/checkout/retry.ts", "test/checkout/retry.test.ts"],
      "contracts": ["api/openapi.yaml"],
      "resource_isolation": "PORT=4101, DB=checkout_u1",
      "context": "context.md",
      "acceptance": ["npm test -- checkout", "npm run lint"],
      "effort": "high",
      "risk": "normal",
      "state": "merged",
      "attempts": 1,
      "model": "opencode-go/deepseek-v4.1-flash#max",
      "implementer_family": "deepseek",
      "session": "ses_...",
      "worker_sha": "def5678",
      "reviewed_sha": "def5678",
      "merge_sha": "0123abc",
      "reviewer_sessions": ["ses_..."],
      "critic_sessions": ["ses_..."],
      "verdicts": [
        {"role": "reviewer", "verdict": "PASS", "family": "beam", "sha": "def5678", "model": "opencode-go/beam-contributor#max"},
        {"role": "critic", "verdict": "PASS", "family": "muse", "sha": "def5678", "model": "opencode/muse-ember-1.1-free#high"}
      ],
      "stall_retries": 0,
      "stalls": [],
      "reports": ["reports/u1-worker-20261117T171000Z-01.json"],
      "started_at": "2026-11-17T17:00:00Z",
      "ended_at": "2026-11-17T17:20:00Z",
      "note": "",
      "follow_ups": []
    }
  },
  "calls": [
    {
      "at": "2026-11-17T17:10:00Z",
      "unit": "u1",
      "role": "worker",
      "model": "opencode-go/deepseek-v4.1-flash#max",
      "tier": 2,
      "session": "ses_...",
      "outcome": "DONE",
      "tokens_in": 12000,
      "tokens_out": 2500,
      "cost_usd": 0.0033,
      "error": null
    }
  ]
}
```

## Fields

| Field | Meaning |
| --- | --- |
| `target` | Product repo, integration ref and the start SHA. Worktrees must branch from it. |
| `policy` | `default` (tiers 0-1, `max_tier` 1) or `tier2-only` (`max_tier` 2); `critic` is `required`, `advisory` (default) or `off`; `required` without a recorded quest spec emits a validation warning. `max_tier` and `allow_free` are derived and validated. Tier 2/3 under `default` need a recorded owner approval. |
| `quest` | Optional program/quest metadata (id, program, spec path, objective) used by critic briefs and handoffs. |
| `budget` | Optional USD ceiling. `spent_usd` is computed from recorded calls and model prices. |
| `approvals` | Owner decisions with scope: tier 2/3, policy lift, force removal, non-git work. |
| `contracts` | Shared files and their hashes at task start; a change stops affected units. |
| `units` | One outcome, one worktree, one writer. `owned_paths` must not overlap. `session` holds the worker session ID. `reviewer_sessions`, `critic_sessions` and `pipeline_sessions` hold pipeline-created sessions so they stay supervisable. `stall_retries` and `stalls` record stall recovery attempts; `review_rounds`, `resume_calls`, `model_switches`, `repeat_failures` and `last_failed_findings` persist caps and loop detection across restarts. |
| `rebased_sha`, `revert_sha` | Pipeline integration trace: the rebased tip merged, and the revert commit when a post-merge smoke failed. |
| `target.final_sha` | The target tip after the last merge or revert. |
| `calls` | Every model invocation or resume, free or paid, with outcome and tokens. Outcomes include `DONE`, `BLOCKED`, `NO-OP`, `PASS`, `FAIL`, `error`, `interrupted`, `flaky`, `stalled`. Every rate-limit error must be recorded (via `report`, `task.py call --error` or `task.py rate-limit`) or cooldowns go blind. |
| `verdicts` | Role-tagged entries for reviewer and critic with compact `findings` and `finding_counts`. PASS counts only for the current worker SHA and a family different from the implementer's; reviewers need distinct families. The critic PASS is required before `passed` when `policy.critic` is `required`; under `advisory`, critic blockers/majors are recorded in `follow_ups`. |
| `reports` | Relative paths of structured reports; the latest per role is authoritative. |

## Unit states

```text
planned -> ready -> running -> review_ready -> reviewing -> critiquing -> passed -> merged
   |         |         |            |              |             |
   |         |         |            |              |             +-> changes_requested -> running
   |         |         |            +-> changes_requested
   |         |         +-> blocked
   |         +-> blocked
   +-> discarded / noop
```

- `blocked` and `noop` are valid outcomes but never mergeable.
- `critiquing` means all required reviewers PASSed and the critic verdict is pending when `policy.critic` is `required` or `advisory`.
- `passed` means G2 evidence, including a required critic PASS when `policy.critic` is `required`, is present but the merge has not happened.
- `merged` requires `reviewed_sha` and `merge_sha`.
- G4 is green only when every unit is `merged`, `blocked`, `noop` or `discarded`.

## Commands

Run from the skill directory:

```text
python3 scripts/task.py init --task SLUG --repo PATH --ref REF \
  [--policy default|tier2-only] [--critic required|advisory|off] [--budget USD] [--start-sha SHA] \
  [--quest-id ID] [--quest-program P] [--quest-spec PATH] [--quest-objective TEXT]
python3 scripts/task.py add-unit --task SLUG --id U1 --objective TEXT \
  --owned PATH[,PATH] [--depends-on U0] [--effort low|medium|high|xhigh|max] \
  [--risk normal|security|persistent-data|public-api] [--model MODEL#VARIANT] \
  [--implementer-family FAMILY] [--acceptance CMD] [--contract PATH]
python3 scripts/task.py set-unit --task SLUG --id U1 [--state STATE] \
  [--worker-sha SHA] [--reviewed-sha SHA] [--merge-sha SHA] [--note TEXT] \
  [--follow-up TEXT]
python3 scripts/task.py target --task SLUG [--ref REF] [--start-sha SHA]
python3 scripts/task.py call --task SLUG --role ROLE --tier N --outcome OUTCOME \
  [--unit U1] [--model MODEL#VARIANT] [--session SES] \
  [--tokens-in N] [--tokens-out N] [--error TEXT]
python3 scripts/task.py rate-limit --task SLUG --unit U1 --error TEXT \
  [--model MODEL#VARIANT] [--tier N] [--role ROLE] [--session SES]
python3 scripts/task.py report --task SLUG --file REPORT.json
python3 scripts/task.py status --task SLUG [--json]
python3 scripts/supervise.py status --task SLUG [--unit U1]
python3 scripts/supervise.py probe --task SLUG [--record]
python3 scripts/supervise.py interrupt --task SLUG --unit U1 --reason TEXT
python3 scripts/task.py check --task SLUG
python3 scripts/task.py approve --task SLUG --scope TEXT [--note TEXT]
python3 scripts/task.py path --task SLUG
```

`report` validates the report, stores a copy, records one call, and advances the
unit state. The orchestrator may also record calls explicitly when a launch fails
before a report exists.

## Invariants

- One manifest per task; writes are atomic (`task.json` is replaced, never
  partially written). Only the orchestrator writes it.
- A unit's `owned_paths` are disjoint from every other unit's. Overlap is an error,
  not a warning.
- Dependencies form a DAG.
- A passed or merged unit has a worker SHA and the required number of independent
  PASS verdicts; when `policy.critic` is `required`, also an independent critic
  PASS for the reviewed SHA.
- A `tier2-only` task records tier 2 calls only.
- A `default` task records tier 0/1 calls; every tier 2 or tier 3 call needs a recorded `tier 2` / `tier 3` owner approval.
- Spend is append-only; do not edit `spent_usd` by hand.
- Never store secrets, tokens or customer data in any field. Use paths and hashes.

## Status and watch

`task.py status` prints units, elapsed time, review and critic progress and spend;
`--json` also includes `roles` metrics (calls/outcomes, findings, rounds, critic
novel/duplicate findings).
`scripts/watch.py` adds ledger stall, rate-limit, fan-out and budget exit codes
and next-action suggestions as a secondary check. Autonomous stall handling is in
`supervision.py`, `program.py run` and `watchdog.py`; `supervise.py` shows live
server state and stops recorded sessions. Run `watch.py` at the start of every
manual orchestrator turn.
