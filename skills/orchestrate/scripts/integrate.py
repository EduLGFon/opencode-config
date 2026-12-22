#!/usr/bin/env python3
"""One-shot unit integration: premerge gate, rebase, range-diff, merge, smoke.

The orchestrator (or pipeline.py) may merge; this tool never resolves a conflict
and never rewrites the target history. It fails closed and reverts a bad merge.

Examples:
    integrate.py --task demo --unit u1
    integrate.py --task demo --unit u1 --dry-run --json
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import gate
import supervision
import tasklib

SKILL_DIR = Path(__file__).resolve().parent
DEFAULT_CHECK_TIMEOUT = 900
RANGE_LINE = re.compile(r"^\d+:\s+[0-9a-f]+\s")


def git(cwd: Path | str, *args: str, timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def tail(path: Path, text: str, limit: int = 200_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text[-limit:])


class Store:
    """Minimal manifest store; pipeline.py passes its locked store instead."""

    def __init__(self, slug: str) -> None:
        self.slug = slug

    def load(self) -> dict:
        return tasklib.load(self.slug)

    def update(self, mutate) -> dict:
        manifest = tasklib.load(self.slug)
        result = mutate(manifest)
        tasklib.save(self.slug, manifest)
        return result


def compact_rows(rows: list[dict]) -> list[dict]:
    compact: list[dict] = []
    for row in rows:
        entry = {"cmd": row["cmd"], "exit": row["exit"], "duration_s": row["duration_s"]}
        for key in ("flaky", "attempts", "first_exit"):
            if key in row:
                entry[key] = row[key]
        compact.append(entry)
    return compact


def run_check(cmd: str, cwd: Path, timeout: int) -> dict:
    started = time.monotonic()
    try:
        result = supervision.run_process_group(
            cmd,
            cwd=cwd,
            shell=True,
            timeout_s=timeout,
            heartbeat=supervision.heartbeat_path(),
        )
        code = int(result["exit"])
        output = (result["stdout"] + "\n" + result["stderr"]).strip()
        if result.get("timed_out"):
            code = 124
            output = f"timeout after {timeout}s (process group killed)\n{output}"
    except OSError as error:
        code = 1
        output = f"cannot run: {error}"
    return {
        "cmd": cmd,
        "exit": code,
        "duration_s": round(time.monotonic() - started, 2),
        "output": output,
        "output_tail": output[-4000:],
    }


def patches_equal(text: str) -> bool:
    lines = [line for line in text.splitlines() if RANGE_LINE.match(line)]
    if not lines:
        return False
    return all(" = " in line for line in lines)


class Integrator:
    def __init__(
        self,
        task: str,
        unit_id: str,
        *,
        store=None,
        dry_run: bool = False,
        check_timeout: int = DEFAULT_CHECK_TIMEOUT,
    ) -> None:
        self.task = task
        self.unit_id = unit_id
        self.store = store or Store(task)
        self.dry_run = dry_run
        self.check_timeout = check_timeout

    # ------------------------------------------------------------------ helpers

    def premerge(self) -> tuple[bool, list[dict], list[str]]:
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SKILL_DIR / "gate.py"),
                    "premerge",
                    "--task",
                    self.task,
                    "--unit",
                    self.unit_id,
                    "--json",
                ],
                text=True,
                capture_output=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return False, [], [f"premerge gate failed to run: {error}"]
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        checks = payload.get("checks") or []
        findings = payload.get("findings") or []
        if proc.returncode != 0:
            return False, checks, findings
        return True, checks, findings

    def acquire_lock(self, repo: Path) -> tuple[object | None, str]:
        path = gate.lock_path(str(repo))
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            handle.close()
            return None, f"another orchestrator holds {path.name}"
        return handle, ""

    @staticmethod
    def release_lock(handle) -> None:
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def fail(self, error: str, **extra) -> dict:
        return {"ok": False, "merged": False, "error": error, **extra}

    # --------------------------------------------------------------------- run

    def run(self) -> dict:
        manifest = self.store.load()
        unit = (manifest.get("units") or {}).get(self.unit_id)
        if not unit:
            return self.fail(f"unknown unit {self.unit_id}")
        target = manifest.get("target") or {}
        repo = Path(str(target.get("repo") or "")).expanduser()
        ref = str(target.get("ref") or "")
        worktree = Path(str(unit.get("worktree") or "")).expanduser()
        reviewed = str(unit.get("reviewed_sha") or "")
        base = str(unit.get("base_sha") or "")
        if not repo.is_dir():
            return self.fail(f"target repo missing: {repo}")
        if not worktree.is_dir():
            return self.fail(f"unit worktree missing: {worktree}")
        if not tasklib.SHA_RE.match(reviewed) or not tasklib.SHA_RE.match(base):
            return self.fail("unit reviewed_sha or base_sha is not a SHA")

        ok, checks, findings = self.premerge()
        if not ok:
            return self.fail("premerge gate failed", checks=checks, findings=findings)

        handle, lock_error = self.acquire_lock(repo)
        if handle is None:
            return self.fail(lock_error, checks=checks)
        try:
            return self._run_locked(manifest, unit, repo, ref, worktree, reviewed, base, checks)
        finally:
            self.release_lock(handle)

    def _run_locked(
        self,
        manifest: dict,
        unit: dict,
        repo: Path,
        ref: str,
        worktree: Path,
        reviewed: str,
        base: str,
        checks: list[dict],
    ) -> dict:
        # Re-check shared state after the premerge gate released its own lock.
        code, dirty, err = git(repo, "status", "--porcelain")
        if code != 0 or dirty:
            return self.fail("target became dirty or unreadable", checks=checks)
        code, head, err = git(repo, "rev-parse", "HEAD")
        if code != 0:
            return self.fail(f"cannot read target HEAD: {err}")
        target_before = head.strip()
        code, ref_sha, err = git(repo, "rev-parse", ref)
        if code != 0 or ref_sha != target_before:
            return self.fail(f"target ref {ref!r} moved or cannot be resolved")
        code, current, _err = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if code != 0:
            return self.fail("cannot read target branch")
        if current != "HEAD" and ref and not tasklib.SHA_RE.match(ref) and current != ref:
            return self.fail(f"target checkout is on {current}, expected {ref}")
        code, branch, err = git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
        if code != 0 or branch == "HEAD":
            return self.fail("unit worktree is not on a branch")
        code, unit_head, err = git(worktree, "rev-parse", "HEAD")
        if code != 0 or unit_head != reviewed:
            return self.fail("unit HEAD moved after review")

        rebased = reviewed
        rebased_now = git(repo, "merge-base", "--is-ancestor", target_before, reviewed)[0] == 0
        if not rebased_now:
            code, out, err = git(worktree, "rebase", target_before, timeout=self.check_timeout)
            if code != 0:
                git(worktree, "rebase", "--abort")
                return self.fail(f"rebase conflict: {err or out}", checks=checks)
            code, rebased, err = git(worktree, "rev-parse", "HEAD")
            if code != 0:
                return self.fail(f"cannot read rebased SHA: {err}")
            code, out, err = git(
                repo, "range-diff", f"{base}..{reviewed}", f"{target_before}..{rebased}"
            )
            if code != 0 or not patches_equal(out):
                return self.fail(
                    "rebase changed the patch; a fresh review is required",
                    range_diff=out[-4000:],
                    checks=checks,
                )

        # Checks after rebase. A clean range-diff carries the review over.
        check_rows: list[dict] = []
        for cmd in unit.get("acceptance") or []:
            row = run_check(str(cmd), worktree, self.check_timeout)
            evidence = (
                tasklib.evidence_dir(self.task)
                / f"{self.unit_id}-postrebase-{len(check_rows) + 1}.log"
            )
            tail(evidence, row.pop("output"))
            check_rows.append(row)
            if row["exit"] != 0:
                return self.fail(
                    f"acceptance failed after rebase: {cmd}", checks=checks, check_rows=check_rows
                )

        if self.dry_run:
            return {
                "ok": True,
                "merged": False,
                "dry_run": True,
                "target_before": target_before,
                "rebased_sha": rebased,
                "checks": checks,
                "check_rows": compact_rows(check_rows),
            }

        code, out, err = git(
            repo,
            "merge",
            "--no-ff",
            rebased,
            "-m",
            f"Merge {unit.get('branch') or self.unit_id} ({self.task}/{self.unit_id})",
            timeout=self.check_timeout,
        )
        if code != 0:
            git(repo, "merge", "--abort")
            return self.fail(f"merge failed: {err or out}", checks=checks, check_rows=check_rows)
        code, merge_sha, err = git(repo, "rev-parse", "HEAD")
        if code != 0:
            return self.fail(f"cannot read merge SHA: {err}")

        code, expected, _ = git(repo, "diff", "--name-only", f"{base}..{reviewed}")
        code2, added, _ = git(repo, "diff", "--name-only", f"{target_before}..{merge_sha}")
        if code != 0 or code2 != 0:
            git(repo, "revert", "-m", "1", merge_sha, "--no-edit")
            return self.fail("cannot verify merge scope")
        if sorted(expected.splitlines()) != sorted(added.splitlines()):
            git(repo, "revert", "-m", "1", merge_sha, "--no-edit")
            return self.fail(
                "merge adds more than the unit diff",
                expected=expected.splitlines(),
                added=added.splitlines(),
            )

        def record(manifest_mut: dict) -> None:
            target_unit = manifest_mut["units"][self.unit_id]
            target_unit["state"] = "merged"
            target_unit["merge_sha"] = merge_sha
            target_unit["rebased_sha"] = rebased
            target_unit["ended_at"] = tasklib.now()
            target_mut = manifest_mut.setdefault("target", {})
            target_mut["final_sha"] = merge_sha

        self.store.update(record)

        # Post-merge smoke. The unit acceptance is the fastest repo-specific proxy.
        smoke_rows: list[dict] = []
        for cmd in unit.get("acceptance") or []:
            base_name = f"{self.unit_id}-smoke-{len(smoke_rows) + 1}"
            row = run_check(str(cmd), repo, self.check_timeout)
            evidence = tasklib.evidence_dir(self.task) / f"{base_name}.log"
            if row["exit"] != 0:
                first = row
                tail(evidence, first.pop("output"))
                retry = run_check(str(cmd), repo, self.check_timeout)
                retry["attempts"] = 2
                retry["first_exit"] = first["exit"]
                retry["flaky"] = retry["exit"] == 0
                evidence = tasklib.evidence_dir(self.task) / f"{base_name}-retry.log"
                row = retry
            tail(evidence, row.pop("output"))
            smoke_rows.append(row)
            if row["exit"] != 0:
                code, out, err = git(repo, "revert", "-m", "1", merge_sha, "--no-edit")
                revert_sha = git(repo, "rev-parse", "HEAD")[1] if code == 0 else None

                def revert_record(manifest_mut: dict) -> None:
                    target_unit = manifest_mut["units"][self.unit_id]
                    target_unit["state"] = "blocked"
                    target_unit["note"] = f"post-merge smoke failed; merge reverted ({cmd})"
                    target_unit["revert_sha"] = revert_sha
                    manifest_mut.setdefault("target", {})["final_sha"] = revert_sha or merge_sha

                self.store.update(revert_record)
                return {
                    "ok": False,
                    "merged": False,
                    "reverted": code == 0,
                    "error": f"post-merge smoke failed: {cmd}",
                    "merge_sha": merge_sha,
                    "revert_sha": revert_sha,
                    "target_before": target_before,
                    "checks": checks,
                    "check_rows": check_rows,
                    "smoke_rows": smoke_rows,
                }

        return {
            "ok": True,
            "merged": True,
            "target_before": target_before,
            "rebased_sha": rebased,
            "merge_sha": merge_sha,
            "checks": checks,
            "check_rows": compact_rows(check_rows),
            "smoke_rows": compact_rows(smoke_rows),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True)
    parser.add_argument("--unit", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check-timeout", type=int, default=DEFAULT_CHECK_TIMEOUT)
    return parser


def run(args: argparse.Namespace) -> int:
    result = Integrator(
        args.task,
        args.unit,
        dry_run=args.dry_run,
        check_timeout=args.check_timeout,
    ).run()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if result.get("merged"):
            print(f"merged {args.unit} as {result.get('merge_sha')}")
        elif result.get("ok"):
            print(f"{args.unit} ready to merge" + (" (dry run)" if result.get("dry_run") else ""))
        else:
            print(f"FAILED {args.unit}: {result.get('error')}")
        for row in result.get("check_rows") or []:
            print(f"  [{'PASS' if row['exit'] == 0 else 'FAIL'}] {row['cmd']} ({row['exit']})")
    return 0 if result.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
