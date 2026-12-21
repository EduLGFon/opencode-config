# Decisions

## D01 Program runner for ordered quests
Date: 2026-12-21
Decision: Use pre-planned quests under `program.py`, with one task manifest and pipeline run per quest, deterministic handoff JSON and a compact stop card. Normal runs have no orchestrator LLM in the loop; exceptions run in a fresh session via `program.py next`.
Reason: Keep orchestrator context bounded across unbounded quest sequences and keep durable state outside chat.
Consequences: Quest plans are precomputed and can go stale; the runner stops on conflicts instead of replanning. State lives under `/tmp/opencode/orchestrate/programs/<program>/`.

## D02 Blocking critic after reviewers
Date: 2026-12-21
Decision: Add `critic` as a second verdict role after all required reviewers PASS on the same SHA. Critic PASS requires zero blocker/major; critic FAIL requires at least one. New manifests default to `policy.critic: required`; `advisory` and `off` remain available.
Reason: Reviewer checks correctness and evidence; critic checks quest intent fit, design, scope and risk before merge.
Consequences: Task manifests are schema v2 with unified role-tagged `verdicts`; v1 is migrated on load. Critic family must differ from implementer; under tier2-only risk units it may share a reviewer family when the three-family pool is exhausted.

## D03 Supervised waits and backup watchdog
Date: 2026-12-21
Decision: All long-running sessions, scripts and checks run with leases, heartbeats, soft no-progress bounds, hard deadlines and process-group cleanup. `program.py run` is the per-run supervisor; `watchdog.py` is the single-instance backup reaper for stale leases. Stalls interrupt the session, cancel task-owned jobs and retry within policy (max 2 per unit), then block and stop.
Reason: The previous passive turn-triggered watch tools cannot act while a pipeline child is hung and no turn is running.
Consequences: No LLM waits or polls in the mechanical path. Actions are scoped to recorded leases/sessions/process groups and recorded in events; sessions are never deleted.
