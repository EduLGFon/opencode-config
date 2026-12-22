# Verification details (G2)

The orchestrator owns only cheap gates; the reviewer owns the expensive checks.
This file is the detailed procedure behind `SKILL.md` §5.

The mechanical implementation is `gate.py unit --task <slug> --unit <unit>`. It
performs sections 1-4 and 6, fails closed, and prints the checks it ran. Run it;
the rest of this file is the contract it enforces. A green manual review without a
green `gate.py unit` is not G2.

`pipeline.py run-unit` performs this procedure automatically: launch the worker,
extract and ingest its report, verify the worker contract (clean tree, HEAD equal
to the reported SHA, and a new SHA after fixes) before any review call, launch
independent reviewers, run the critic after all required reviewers PASS, forward
collected blockers and majors with acceptance commands to the same worker session
under `required` policy, re-review and re-critique, then run the gate. The manual
procedure below is the contract it follows and the fallback when the pipeline
stops.

## 1. Worker completion

A unit advances only when the worker's first line is `DONE`. `BLOCKED` and `NO-OP`
are valid reports but never mergeable. The report must contain:

- files changed
- every command with its exit code
- acceptance evidence
- the HEAD SHA
- the `git status --porcelain` result
- the structured JSON report from `references/reports.md`

Ingest it with `task.py report --task <slug> --file <report>`. A missing or invalid
JSON block is incomplete evidence; prose alone does not advance the unit.

An empty diff is a `NO-OP`: confirm the objective is already satisfied, record it
in the report and discard the worktree. Never merge an empty commit.

## 2. Clean tree and SHA pinning

Before launching the reviewer:

```text
git -C <wt> status --porcelain
git -C <wt> rev-parse HEAD
```

- `status --porcelain` must be empty. Intended files must be committed; build
  artifacts must be ignored by `.gitignore`, not merged.
- The printed HEAD SHA must equal the SHA in the worker report.
- Put the SHA in the ledger as the reviewed SHA.
- The pipeline runs this check before every review and after every fix. A dirty
  tree, HEAD mismatch or unchanged SHA after a fix sends a mechanical repair
  prompt to the worker; a repeated violation blocks before review calls.

Before merging, verify again that `git -C <wt> rev-parse HEAD` still equals the
reviewed SHA. A commit after the review makes the review stale: re-review or
discard. Never merge a SHA the reviewer did not see.

`gate.py unit` also enforces `commit_hygiene` (no merge commits in unit history,
global author/committer identity, no per-repo identity override) and
`report_coverage` (worker and current reviewer PASS report files match the diff,
reviewer commands exit 0, reviewer acceptance covers every unit acceptance
criterion).

## 3. Diff scope

```text
git -C <wt> diff --name-only <base>..<reviewed SHA>
```

Every path must be a subset of the unit's owned paths. Any outside path fails the
unit. If ownership was expanded, update the ledger first and re-check every other
unit for overlap before re-running this gate.

## 4. Secret scan without reading secrets

Fail immediately if the diff touches secret-looking paths:

```text
.env*  *.pem  *.key  *.p12  *.pfx  *.jks  *.keystore
id_rsa*  id_ed25519*  *.npmrc  *.pypirc
credentials.*  service-account*.json
```

Allow templates such as `.env.example`, `.env.sample` and `.env.template`, but
still scan their added lines for token patterns. Do not open secret files. For
every other added line, scan for private keys, API keys, bearer tokens and
passwords. Redact sensitive command output before putting it in a report or brief.

## 5. Check resource isolation

Checks for different units must not share mutable state. Before launch, assign:

- a distinct port range per worktree
- a temp database or schema per worktree
- a temp cache and artifact directory per worktree
- a temp HOME where the tool writes dotfiles

If the project cannot isolate a resource, serialize that check instead of running
it in parallel. The reviewer uses ephemeral state and never touches shared data.

## 6. Reviewer contract

Launch the reviewer with the brief in `references/briefs.md`, the implementer's
model and family, and an explicitly chosen model:

- `default`: a free model from a family different from the implementer's, first
- `default`: the tier-2 reviewer family in `references/models.md` for high-risk or
  hard units, only after the owner has explicitly said to use tier 2
- `tier2-only`: a different tier-2 family; never a free model or tier 3
- never the implementer's family, and never the agent default by accident

If the only available reviewer is the implementer's family, report BLOCKED rather
than run a non-independent review. A reviewer BLOCKED is an attempt failure:
relaunch with another family or fix the environment; never count it as PASS.
Role selection skips families with recent quota, rate-limit, usage-limit or
unavailable errors.

The reviewer must:

- confirm `git rev-parse HEAD` equals the reviewed SHA
- inspect the diff and changed files; do not re-read the whole repository unless
  the diff requires it
- normal-risk units are diff-only: run the changed tests and their nearest
  dependants, plus a format/lint check scoped to the changed files where possible;
  widen to a package or full suite only when a changed shared file can affect it,
  and state why; verify acceptance criteria against the diff and worker evidence
  instead of rerunning a full acceptance suite just because the worker listed it
- deliver one complete pass listing every substantiated blocker and major; a FAIL
  report requires at least one blocker or major
- risk units (security, persistent-data, public-api) run the full build, format in
  check mode, lint/analyze and full test suite
- treat a behavior change without a new test or explicit manual acceptance
  evidence as a major finding; for bug fixes verify the regression test would fail
  without the fix, and never accept a skipped test as behavior evidence; require
  `acceptance[].method` with concrete manual steps when no test covers a behavior
- report only defects that survive falsification: state the concrete failure and
  consequence, and try to disprove each candidate against guards, call sites and
  the unchanged side of changed interfaces
- verify every `file:line` exists and account for every changed file; an
  unexamined changed file blocks PASS; no style or formatting findings
- leave tracked files unchanged and clean the artifacts it creates
- report the reviewed SHA, commands, exit codes and severity-ordered findings
- cap minors at 5 and nits at 5; blockers and majors are unlimited
- return PASS only with all commands green and no blocker or major finding
- end with the structured JSON reviewer report; `gate.py unit` parses it

## 7. Flakes

Rerun a failing check once.

- Green on rerun: record it as flaky and continue.
- Fails twice: real failure, fail the unit.
- Never convert a known failure into a pass because one rerun was green.

## 8. Out-of-scope findings

Pre-existing problems outside the reviewed diff are follow-ups. They do not fail
the unit. Record them in the report and do not let them expand the unit's scope.
Behavior changes with no test are not follow-ups; they are major findings inside
the unit.

## 9. Reviewer FAIL handling

The reviewer stays read-only and never commits. On FAIL:

1. Resume the same worker session with all collected blocking findings on the
   current SHA, the failing commands, the review report path and the acceptance
   commands. Do not launch a fresh worker; the resume keeps the implementation
   context and costs one implementation call. The prompt tells the worker to
   report BLOCKED with counter-evidence instead of silently ignoring a wrong
   finding.
2. In manual flow, route purely mechanical findings (format, lint, rename, typo) to
   `utility` with a narrow brief. The pipeline always resumes the worker.
3. Commit the fix, verify clean tree and a new SHA, then re-review with a fresh
   independent reviewer. The reviewer that found the defect never approves its own
   fix.

This keeps one implementation call plus one review call per round. Letting the
reviewer edit would add a writer to the review path, break SHA pinning, and, for
risk units, leak one reviewer's findings into the worktree before the second
independent reviewer sees it.

## 10. Critic after reviewers

After all required reviewers PASS for the reviewed SHA, launch `critic` when
policy is `advisory` (the default for new manifests) or `required`, with
`references/briefs.md` and a family different from the implementer's (prefer a
family not used by reviewers). The brief lists the reviewer's findings already
reported; the critic must report only novel gaps, contradictions or unexamined
risks. It checks quest intent fit, design/contracts, hidden assumptions, risk,
scope discipline and evidence gaps. It does not repeat reviewer test work by
default and reports no style findings. Dead code, speculative abstraction or
duplication is minor unless it causes a concrete failure or contract cost. A
`required` policy without a recorded quest spec is a validation warning.
PASS requires zero blocker/major; FAIL requires at least one blocker/major. Under
`required`, FAIL triggers worker fix -> reviewer re-PASS -> critic re-run and
`gate.py unit` fails closed without critic PASS on the reviewed SHA. Under
`advisory`, blockers/majors become follow-ups and merge continues; `off` skips the
critic.

## G2 checklist

- [ ] `gate.py unit` PASS (mechanical checks below)
- [ ] worker contract verified before review: clean tree, HEAD = reported SHA, new SHA after fixes
- [ ] commit hygiene: global identity, no merge commits, no per-repo identity override
- [ ] report coverage: worker/reviewer files match diff, reviewer commands green, acceptance criteria covered
- [ ] worker reported DONE, with structured JSON evidence, HEAD SHA and clean status
- [ ] no empty diff; NO-OP units are discarded, not merged
- [ ] `git status --porcelain` empty
- [ ] HEAD equals reported SHA and reviewed SHA
- [ ] diff paths within owned paths; ownership changes re-checked
- [ ] no secret paths; templates scanned without opening secrets
- [ ] check resources isolated or serialized
- [ ] reviewer model family differs from the implementer's and respects the task model policy
- [ ] risk-appropriate checks pass: scoped for normal, full suite for risk units
- [ ] behavior changes covered by tests or explicit manual evidence
- [ ] reviewer PASS, no blocker or major, evidence includes commands and exit codes
- [ ] critic PASS for the reviewed SHA when policy requires it; no blocker/major
- [ ] every changed file examined; each finding names a concrete failure
- [ ] review scope matched risk: diff-only for normal, full suite for risk units
- [ ] flakes recorded, not silently passed
- [ ] out-of-scope findings moved to follow-ups
