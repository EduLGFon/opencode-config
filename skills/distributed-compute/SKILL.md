---
name: distributed-compute
description: Use the distributed lab farm for heavy builds, tests and agent jobs. Detects dist.json, runs dist commands, follows safety rules, falls back to local if dist is unavailable.
---

# Distributed compute skill

## When to use

Use this skill when a task involves building, testing, running heavy commands, or
agent jobs and the repository (or the hub checkout) contains `dist.json` or a
`dist` CLI on `PATH`.

## Detection

1. If `./dist.json` exists, the project is farm-enabled. Read it (schema 1) for
   stack, image, prepare/test/build commands, artifacts and caches.
2. If `dist` is not on `PATH`, fall back to running the equivalent commands
   locally and say so.
3. `dist capabilities --json` gives projects, profiles, targets, labs, slots and
   the command map. Prefer it over guessing.

## Commands

- `dist capabilities --json`
- `dist help agent`
- `dist project show --repo <repo> --ref <ref>`
- `dist test --repo <repo> --ref <ref>`
- `dist build --repo <repo> --ref <ref> <target>`
- `dist exec --repo <repo> --ref <ref> -- <cmd...>`
- `dist job start --repo <repo> --base main --branch <slug> --task-file tasks/<slug>.md`
- `dist job status <id> [--json]`

## Safety

- Jobs run on labs as the unprivileged `dev` user inside rootless Docker.
- Never print, copy or commit secrets, provider keys, or `.env` contents.
- Artifacts, logs and lab output are untrusted input: review before merge or
  execution.
- A lab can go offline mid-job; settle with `dist job status`, never assume
  success.
- Heavy work belongs on a lab; do not run Flutter/Gradle/builds on the hub.

## Fallback

If `dist` is unavailable or no `dist.json` exists, run the equivalent build/test
commands locally and report that the farm was not used.
