#!/usr/bin/env python3
"""Read-only G2/G3/G4 gates. This tool never merges, rebases, commits or edits.

Examples:
    gate.py unit --task demo --unit u1
    gate.py premerge --task demo --unit u1 --json
    gate.py owner --task demo

Exit code 0 when the gate passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import sys
from pathlib import Path

import tasklib
from gate_g2 import g2_checks
from gate_utils import (
    HUNK_RE,
    PLACEHOLDERS,
    SECRET_ALLOW,
    SECRET_LINE_PATTERNS,
    SECRET_PATH_PATTERNS,
    added_lines,
    counted_verdicts,
    git,
    latest_role,
    line_label,
    load_reports,
    norm_path,
    path_in_scope,
    run,
    secret_path_label,
    valid_sha,
    verdict_report_problems,
    verdict_summary,
    verdicts,
)

LOCK_DIR = Path("/tmp/opencode/orchestrate")

def lock_path(repo: str) -> Path:
    digest = hashlib.sha256(str(Path(repo).expanduser().resolve()).encode()).hexdigest()
    return LOCK_DIR / f"{digest}.lock"


def emit(args: argparse.Namespace, gate: str, checks: list[dict], findings: list[str], **extra) -> int:
    passed = bool(checks) and all(item["pass"] for item in checks) and not extra.get("errors")
    if args.json:
        payload = {"gate": gate, "pass": passed, "checks": checks, "findings": findings}
        payload.update(extra)
        print(json.dumps(payload, indent=2))
    else:
        print(f"{gate} gate")
        for item in checks:
            print(f"  [{'PASS' if item['pass'] else 'FAIL'}] {item['name']}: {item['detail']}")
        for warning in extra.get("warnings", []):
            print(f"WARN: {warning}")
        for error in extra.get("errors", []):
            print(f"ERROR: {error}")
        if findings:
            print("FINDINGS")
            for finding in findings:
                print(f"- {finding}")
        print("PASS" if passed else "FAIL")
    return 0 if passed else 1


def cmd_unit(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    checks, findings, _unit = g2_checks(manifest, args.task, args.unit)
    return emit(args, "G2", checks, findings)


def cmd_premerge(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    if not isinstance(manifest, dict):
        manifest = {}
    checks, findings, unit = g2_checks(manifest, args.task, args.unit)
    g2_pass = bool(checks) and all(item["pass"] for item in checks)
    checks.insert(
        0,
        {
            "name": "g2",
            "pass": g2_pass,
            "detail": "G2 passed" if g2_pass else "G2 failed",
        },
    )

    target = manifest.get("target", {})
    target_repo = target.get("repo", "") if isinstance(target, dict) else ""
    repo = Path(target_repo).expanduser() if isinstance(target_repo, str) and target_repo else None
    if repo is None or not repo.is_dir():
        checks.append({"name": "target_clean", "pass": False, "detail": "target repo missing"})
    else:
        code, out, err = git(repo, "status", "--porcelain")
        if code != 0:
            checks.append(
                {"name": "target_clean", "pass": False, "detail": f"git status failed: {err or out}"}
            )
        elif out:
            checks.append(
                {
                    "name": "target_clean",
                    "pass": False,
                    "detail": f"target is dirty: {len(out.splitlines())} change(s)",
                }
            )
        else:
            checks.append({"name": "target_clean", "pass": True, "detail": "target is clean"})

    reviewed = unit.get("reviewed_sha") if isinstance(unit, dict) else None
    reviewed_ok = valid_sha(reviewed)
    checks.append(
        {
            "name": "reviewed_sha",
            "pass": reviewed_ok,
            "detail": f"reviewed SHA {reviewed}" if reviewed_ok else "reviewed SHA missing or invalid",
        }
    )

    unit_worktree = unit.get("worktree") if isinstance(unit, dict) else None
    if isinstance(unit_worktree, str) and unit_worktree and Path(unit_worktree).is_dir():
        code, out, err = git(unit_worktree, "status", "--porcelain")
        clean = code == 0 and not out
        checks.append(
            {
                "name": "worktree_clean",
                "pass": clean,
                "detail": "unit worktree clean" if clean else f"unit worktree dirty: {err or out}",
            }
        )
    else:
        checks.append(
            {"name": "worktree_clean", "pass": False, "detail": "unit worktree missing"}
        )

    if repo is not None:
        path = lock_path(str(repo))
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = None
        try:
            handle = path.open("a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                checks.append(
                    {"name": "merge_lock", "pass": True, "detail": f"acquired {path.name}"}
                )
            except (BlockingIOError, OSError):
                checks.append(
                    {
                        "name": "merge_lock",
                        "pass": False,
                        "detail": f"another orchestrator holds {path.name}",
                    }
                )
        except OSError as error:
            checks.append(
                {"name": "merge_lock", "pass": False, "detail": f"cannot open lock: {error}"}
            )
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                handle.close()
    else:
        checks.append({"name": "merge_lock", "pass": False, "detail": "no target repo"})

    return emit(args, "G3", checks, findings)


def cmd_owner(args: argparse.Namespace) -> int:
    manifest = tasklib.load(args.task)
    if not isinstance(manifest, dict):
        errors, warnings, units = ["manifest must be a JSON object"], [], {}
    else:
        units_value = manifest.get("units")
        if not isinstance(units_value, dict):
            errors, warnings, units = ["manifest units is not an object"], [], {}
        else:
            units = units_value
            try:
                errors, warnings = tasklib.owner_check(manifest)
            except (AttributeError, TypeError, ValueError) as error:
                errors, warnings = [f"malformed manifest: {error}"], []
    checks: list[dict] = [
        {
            "name": "owner_check",
            "pass": not errors,
            "detail": "owner_check clean" if not errors else "; ".join(errors),
        }
    ]
    findings: list[str] = list(errors)

    merged_problems: list[str] = []
    merged_count = 0
    for uid, unit in units.items():
        if not isinstance(unit, dict):
            merged_problems.append(f"{uid}: malformed unit")
            continue
        if unit.get("state") != "merged":
            continue
        merged_count += 1
        reviewed = unit.get("reviewed_sha")
        if not valid_sha(reviewed):
            merged_problems.append(f"{uid}: merged without reviewed_sha")
        families, same, _stale = verdict_summary(unit)
        required = tasklib.required_reviews(unit)
        if len(families) < required:
            merged_problems.append(
                f"{uid}: {len(families)}/{required} independent PASS families"
            )
        if same:
            merged_problems.append(
                f"{uid}: implementer family counted: {', '.join(same)}"
            )
        if tasklib.critic_mode(manifest) == "required":
            cfamilies, csame, _cstale = verdict_summary(unit, "critic")
            if len(cfamilies) < 1:
                merged_problems.append(f"{uid}: 0/1 independent critic PASS")
            if csame:
                merged_problems.append(
                    f"{uid}: implementer family critic counted: {', '.join(csame)}"
                )
    checks.append(
        {
            "name": "merged_units",
            "pass": not merged_problems,
            "detail": (
                f"{merged_count} merged unit(s) verified"
                if not merged_problems
                else "; ".join(merged_problems)
            ),
        }
    )
    findings.extend(merged_problems)
    return emit(args, "G4", checks, findings, errors=errors, warnings=warnings)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    unit = sub.add_parser("unit", help="G2 unit gate")
    unit.add_argument("--task", required=True)
    unit.add_argument("--unit", required=True)
    unit.add_argument("--json", action="store_true")
    unit.set_defaults(func=cmd_unit)

    premerge = sub.add_parser("premerge", help="G3 read-only premerge gate")
    premerge.add_argument("--task", required=True)
    premerge.add_argument("--unit", required=True)
    premerge.add_argument("--json", action="store_true")
    premerge.set_defaults(func=cmd_premerge)

    owner = sub.add_parser("owner", help="G4 owner gate")
    owner.add_argument("--task", required=True)
    owner.add_argument("--json", action="store_true")
    owner.set_defaults(func=cmd_owner)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
