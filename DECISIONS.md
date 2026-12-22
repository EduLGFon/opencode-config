# Decisions


## D01 Program runner for ordered quests
Date: 2026-12-21
Decision: Use pre-planned quests under `program.py`, with one task manifest and pipeline run per quest, deterministic handoff JSON and a compact stop card. Normal runs have no orchestrator LLM in the loop; exceptions run in a fresh session via `program.py next`.
Reason: Keep orchestrator context bounded across unbounded quest sequences and keep durable state outside chat.
Consequences: Quest plans are precomputed and can go stale; the runner stops on conflicts instead of replanning. State lives under `/tmp/opencode/orchestrate/programs/<program>/`.

## D02 Blocking critic after reviewers
Status: superseded by D04.
Date: 2026-12-21
Decision: Add `critic` as a second verdict role after all required reviewers PASS on the same SHA. Critic PASS requires zero blocker/major; critic FAIL requires at least one. New manifests default to `policy.critic: required`; `advisory` and `off` remain available.
Reason: Reviewer checks correctness and evidence; critic checks quest intent fit, design, scope and risk before merge.
Consequences: Task manifests are schema v2 with unified role-tagged `verdicts`; v1 is migrated on load. Critic family must differ from implementer; under tier2-only risk units it may share a reviewer family when the three-family pool is exhausted.

## D03 Supervised waits and backup watchdog
Date: 2026-12-21
Decision: All long-running sessions, scripts and checks run with leases, heartbeats, soft no-progress bounds, hard deadlines and process-group cleanup. `program.py run` is the per-run supervisor; `watchdog.py` is the single-instance backup reaper for stale leases. Stalls interrupt the session, cancel task-owned jobs and retry within policy (max 2 per unit), then block and stop.
Reason: The previous passive turn-triggered watch tools cannot act while a pipeline child is hung and no turn is running.
Consequences: No LLM waits or polls in the mechanical path. Actions are scoped to recorded leases/sessions/process groups and recorded in events; sessions are never deleted.

## D04 Advisory critic by default
Date: 2026-12-22
Decision: New task manifests and programs default to `policy.critic: advisory`. `required` is opt-in for risk units or quests with a recorded spec; `off` still skips the critic.
Reason: In the first full run (fracttal-prod-followups, 4 critic calls) the critic produced no blocker/major the reviewer had not already flagged; its single FAIL was a severity bump of a reviewer minor, contradicted by a second critic on the same SHA. It added about 44 minutes of wall time and duplicated reviewer findings.
Consequences: Advisory critic still runs after reviewers PASS, records blockers/majors as `follow_ups`, and never blocks merge on verdict; operational failures (stall, no family, missing report) still block. Existing explicit `required` manifests are unchanged; v1 migration stays `off`. Supersedes D02.

## D05 Role contract enforcement and observability
Date: 2026-12-22
Decision: Verify the worker contract before review (clean tree, HEAD = reported SHA, new SHA after fixes) and repair violations by re-prompting the worker. Role selection skips families cooling down from quota, rate-limit, usage-limit or unavailable errors. Reviewer and critic FAIL require a blocker or major; reviewer briefs scope acceptance checks by risk; critic briefs list reviewer findings and require novel gaps only. Verdicts store compact findings and counts, `status --json` reports role metrics, orchestrator may launch critic, `agents/explore.md` owns read-only exploration, and agent defaults must be free tier 0/1.
Reason: Run evidence showed dirty worker reports, repeated quota errors, duplicate critic findings and long review loops; prompts alone did not enforce these boundaries.
Consequences: Pipeline repairs or blocks contract violations before spending review calls; rate-limited families are skipped automatically; `utility` stays manual-flow only; `required` critic without a quest spec warns.

## D06 Role quality gates and cross-task state
Date: 2026-12-22
Decision: Select role variants by role (high for workers/reviewers/critics, low for explore/utility). Share rate-limit cooldowns across tasks. Persist review/resume caps and block repeated identical findings. Gate checks commit hygiene, report file/acceptance coverage, reviewer command success and advisory critic report structure. Reviewer/critic FAIL require blocker/major; bug fixes need regression evidence and `acceptance[].method`. Post-merge smoke retries once before revert. Quest specs use the six-section template and are required when `policy.critic` is `required`; `task.py metrics` aggregates role/model metrics across tasks.
Reason: Reviewers and critics ran at low variants, quota waves repeated across tasks, caps reset on restart, and gate evidence relied on prompt compliance.
Consequences: Higher review quality at free-tier cost; stale/false evidence and repeated loops fail earlier; smoke flake no longer forces revert; program quests need structured specs.

## D07 File mailbox for peer agent coordination
Date: 2026-12-22
Decision: Peer agents and orchestrators sharing a repo coordinate through a file mailbox under `<git-common-dir>/coord/` (`skills/coordinate/scripts/coord.py`): presence heartbeats, append-only JSONL messages with per-agent cursors, TTL path claims with conservative overlap checks, and proposals/votes with deadlines plus an append-only decision log. A plugin (`plugins/coordinate/`) exposes session-scoped `coord_*` tools and an opt-in write guard for registered guarded sessions. State stays untracked and host-local.
Reason: Zero-infrastructure, harness-agnostic coordination shared across worktrees was needed now; a SQLite or MCP broker is deferred until cross-host or higher-contention needs appear.
Consequences: No daemon, so deadlines resolve lazily on reads and votes; claims expire by wall clock and glob overlap is conservative; shell writes bypass the guard; guard infrastructure errors fail open; each writer session claims its own paths while orchestrators coordinate scope via messages and proposals.

## D08 Automatic presence and mailbox context injection
Date: 2026-12-22
Decision: The coordinate plugin auto-registers active sessions with guard off on tool use (throttled `heartbeat --create`) and runs `coord.py brief` from a `session.hook("context")` before each model request. `brief` ensures guard-off presence, refreshes active claims, peeks unread messages without advancing the cursor, and injects a labeled `<coordination-mailbox>` system block when peers, peer claims, unread messages, open proposals or recent decisions exist. Explicit `coord_register` or `register --guard` remains the only way to enable the write guard.
Reason: Pull-only mailboxes left messages unseen until a model called `coord_inbox`, and sessions only appeared after explicit registration; active models should discover peers and unread state automatically without forcing a write guard on ordinary sessions.
Consequences: Every active plugin session in a git repo appears live with guard off; each model request costs a short Python `brief` call and may carry a dynamic system part that stays stable while mailbox state is unchanged; unread messages repeat until `coord_inbox` advances the cursor; injected mailbox content is labeled untrusted data; guard protection still requires explicit registration and still excludes shell writes.

## D09 Push wake for mailbox events
Date: 2026-12-22
Decision: Mailbox writes push wakes through `opencode api post /api/session/<id>/prompt` with delivery `queue`. Direct sends wake `ses_...` recipients, broadcasts wake live session peers except the sender, proposals wake other live participants, and a vote closing a proposal wakes the proposer. Wake prompts carry event metadata and a no-ack instruction, never message bodies. Per-target state in `wakes/<target>.json` dedupes refs and applies a read-aware 5s cooldown for unread message wakes. `COORD_NO_WAKE=1` disables wake; failures are non-fatal.
Reason: Context injection only reaches a session when it next makes a model call; idle peers had to be prompted by the user. Active sessions should start a peer turn on messages and proposals without polling or a daemon.
Consequences: Every wake starts a real model turn and costs tokens, so prompts forbid bare acknowledgements and cooldown/dedupe suppress bursts; only OpenCode session ids can be woken; wake relies on the local `opencode` CLI and API, with context injection and `coord_inbox` as fallback; message content is fetched by the peer, not embedded in the wake prompt; queued delivery waits for current work instead of interrupting it.
