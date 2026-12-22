#!/usr/bin/env python3
"""G2 unit gate checks."""

from __future__ import annotations

from pathlib import Path

import tasklib
from gate_utils import (
    added_lines,
    counted_verdicts,
    criterion_covered,
    git,
    latest_role,
    line_label,
    load_reports,
    norm_path,
    path_in_scope,
    secret_path_label,
    valid_sha,
    verdict_report_problems,
    verdict_summary,
    verdicts,
)

def g2_checks(manifest: dict, slug: str, uid: str) -> tuple[list[dict], list[str], dict | None]:
    checks: list[dict] = []
    findings: list[str] = []

    def ok(name: str, detail: str) -> None:
        checks.append({"name": name, "pass": True, "detail": detail})

    def fail(name: str, detail: str) -> None:
        checks.append({"name": name, "pass": False, "detail": detail})
        findings.append(f"{name}: {detail}")

    if not isinstance(manifest, dict):
        fail("manifest", "manifest must be a JSON object")
        return checks, findings, None
    try:
        errors, _warnings = tasklib.validate_manifest(manifest)
    except (AttributeError, TypeError, ValueError) as error:
        errors = [f"malformed manifest: {error}"]
    if errors:
        fail("manifest", "; ".join(errors))
    else:
        ok("manifest", "manifest valid")

    units = manifest.get("units")
    if not isinstance(units, dict) or not units:
        fail("unit_state", "units is not a non-empty object")
        return checks, findings, None
    unit = units.get(uid)
    if not isinstance(unit, dict):
        fail("unit_state", f"unknown or malformed unit: {uid}")
        return checks, findings, None
    state = unit.get("state")
    if state in ("review_ready", "reviewing", "critiquing", "passed"):
        ok("unit_state", f"{uid} state is {state}")
    else:
        fail(
            "unit_state",
            f"{uid} state is {state!r}, expected review_ready/reviewing/critiquing/passed",
        )

    reports, missing = load_reports(slug, unit)
    worker = latest_role(reports, "worker")
    reviewer_reports = [report for report in reports if report.get("role") == "reviewer"]
    if missing:
        fail("reports", f"missing/unreadable report(s): {', '.join(missing)}")
    elif worker is None:
        fail("reports", "no worker report")
    elif not any(report.get("status") == "PASS" for report in reviewer_reports):
        fail("reports", "no reviewer PASS report")
    elif worker.get("status") != "DONE":
        fail("reports", f"latest worker report is {worker.get('status')!r}, expected DONE")
    else:
        ok(
            "reports",
            f"worker DONE, {len(reviewer_reports)} reviewer report(s)",
        )

    worker_sha = unit.get("worker_sha")
    reviewed_sha = unit.get("reviewed_sha")
    base_sha = unit.get("base_sha")
    # Revisions are interpolated into git arguments, so only validated hex may reach git.
    sha_ok = True
    if not valid_sha(worker_sha):
        sha_ok = False
        fail("sha_pin", f"worker_sha invalid: {worker_sha!r}")
    if not valid_sha(reviewed_sha):
        sha_ok = False
        fail("sha_pin", f"reviewed_sha invalid: {reviewed_sha!r}")
    if sha_ok and worker_sha != reviewed_sha:
        sha_ok = False
        fail("sha_pin", f"worker_sha {worker_sha} != reviewed_sha {reviewed_sha}")
    if sha_ok:
        ok("sha_pin", f"worker and reviewed SHA {reviewed_sha}")

    base_ok = valid_sha(base_sha)
    if not base_ok:
        fail("base_sha", f"base_sha invalid: {base_sha!r}")
    else:
        ok("base_sha", f"base SHA {base_sha}")

    worktree_value = unit.get("worktree")
    worktree = (
        Path(worktree_value).expanduser()
        if isinstance(worktree_value, str) and worktree_value
        else None
    )
    worktree_ok = worktree is not None and worktree.is_dir()
    if not worktree_ok:
        fail("worktree_clean", f"worktree missing: {worktree_value!r}")
        fail("head_match", "cannot resolve HEAD without a worktree")
    else:
        code, out, err = git(worktree, "status", "--porcelain")
        if code != 0:
            fail("worktree_clean", f"git status failed: {err or out}")
        elif out:
            fail("worktree_clean", f"dirty tree: {len(out.splitlines())} change(s)")
        else:
            ok("worktree_clean", "clean tree")

        code, head, err = git(worktree, "rev-parse", "HEAD")
        head = head.splitlines()[0] if head else ""
        if code != 0 or not head:
            fail("head_match", f"git rev-parse HEAD failed: {err or out}")
        else:
            def matches(sha) -> bool:
                if not valid_sha(sha):
                    return False
                return head == sha or (len(str(sha)) < 40 and head.startswith(str(sha)))

            if matches(reviewed_sha) and matches(worker_sha):
                ok("head_match", f"HEAD {head}")
            else:
                fail(
                    "head_match",
                    f"HEAD {head} != worker {worker_sha} / reviewed {reviewed_sha}",
                )

    worktree_path = worktree if worktree_ok and worktree is not None else None
    changed: list[str] = []
    if not base_ok:
        fail("diff_scope", "not run: base_sha is not a valid 7-40 lowercase hex SHA")
    elif not sha_ok:
        fail("diff_scope", "not run: worker/reviewed SHA invalid or unequal")
    elif worktree_path is None:
        fail("diff_scope", "not run: worktree missing")
    else:
        code, out, err = git(
            worktree_path,
            "-c",
            "core.quotepath=off",
            "diff",
            "--name-only",
            f"{base_sha}..{reviewed_sha}",
        )
        if code != 0:
            fail("diff_scope", f"git diff failed: {err or out}")
        else:
            changed = [line for line in out.splitlines() if line.strip()]
            if not changed:
                fail("diff_scope", f"empty diff {base_sha}..{reviewed_sha}")
            else:
                owned_value = unit.get("owned_paths", [])
                owned = (
                    [str(item) for item in owned_value]
                    if isinstance(owned_value, list)
                    else []
                )
                outside = [
                    path
                    for path in changed
                    if not any(path_in_scope(path, item) for item in owned)
                ]
                other_units: dict[str, list[str]] = {}
                for other_uid, other in manifest.get("units", {}).items():
                    if other_uid == uid or not isinstance(other, dict):
                        continue
                    if other.get("state") in tasklib.TERMINAL_STATES:
                        continue
                    other_owned = other.get("owned_paths", [])
                    if isinstance(other_owned, list):
                        other_units[other_uid] = [str(item) for item in other_owned]
                foreign = [
                    f"{path} ({other_uid})"
                    for path in changed
                    for other_uid, other_owned in other_units.items()
                    for item in other_owned
                    if path_in_scope(path, item)
                ]
                if outside:
                    fail("diff_scope", "outside owned paths: " + ", ".join(outside))
                elif foreign:
                    fail("diff_scope", "inside another unit's paths: " + ", ".join(foreign))
                else:
                    ok("diff_scope", f"{len(changed)} changed path(s) in scope")

    secret_hits: list[str] = []
    if not base_ok or not sha_ok or worktree_path is None:
        fail("secret_scan", "not run: invalid base/SHA pin or missing worktree")
    else:
        code, paths_out, err = git(
            worktree_path,
            "-c",
            "core.quotepath=off",
            "diff",
            "--name-only",
            f"{base_sha}..{reviewed_sha}",
        )
        paths = paths_out.splitlines() if code == 0 else changed
        for path in paths:
            label = secret_path_label(path)
            if label:
                secret_hits.append(f"{path} (path:{label})")
        code, diff_out, err = git(
            worktree_path,
            "-c",
            "core.quotepath=off",
            "diff",
            "--no-prefix",
            "--unified=0",
            f"{base_sha}..{reviewed_sha}",
        )
        if code != 0:
            secret_hits.append(f"line scan failed: {err or diff_out}")
        else:
            for path, line_no, text in added_lines(diff_out):
                if secret_path_label(path):
                    continue
                label = line_label(text)
                if label:
                    secret_hits.append(f"{path}:{line_no} ({label})")
        if secret_hits:
            fail("secret_scan", "; ".join(secret_hits))
        else:
            ok("secret_scan", "no secret-looking paths or added lines")

    if not base_ok or not sha_ok or worktree_path is None:
        fail("commit_hygiene", "not run: invalid base/SHA pin or missing worktree")
    else:
        code, out, err = git(
            worktree_path,
            "log",
            "--format=%an%x00%ae%x00%cn%x00%ce%x00%P",
            f"{base_sha}..{reviewed_sha}",
        )
        if code != 0:
            fail("commit_hygiene", f"git log failed: {err or out}")
        else:
            commits = [line for line in out.splitlines() if line.strip()]
            hygiene: list[str] = []
            if not commits:
                hygiene.append("no commits between base and reviewed SHA")
            code_name, global_name, _ = git(
                worktree_path, "config", "--global", "--get", "user.name"
            )
            code_email, global_email, _ = git(
                worktree_path, "config", "--global", "--get", "user.email"
            )
            expected_name = global_name.strip() if code_name == 0 else ""
            expected_email = global_email.strip() if code_email == 0 else ""
            if not expected_name or not expected_email:
                hygiene.append("global git user.name/user.email is missing")
            for line in commits:
                parts = line.split("\0")
                if len(parts) < 5:
                    continue
                author_name, author_email, committer_name, committer_email, parents = parts[:5]
                if len(parents.split()) > 1:
                    hygiene.append(f"merge commit in unit history ({author_name})")
                if expected_name and author_name != expected_name:
                    hygiene.append(
                        f"author name {author_name!r} != global {expected_name!r}"
                    )
                if expected_email and author_email != expected_email:
                    hygiene.append(
                        f"author email {author_email!r} != global {expected_email!r}"
                    )
                if expected_name and committer_name != expected_name:
                    hygiene.append(
                        f"committer name {committer_name!r} != global {expected_name!r}"
                    )
                if expected_email and committer_email != expected_email:
                    hygiene.append(
                        f"committer email {committer_email!r} != global {expected_email!r}"
                    )
            code_local, local_name, _ = git(
                worktree_path, "config", "--local", "--get", "user.name"
            )
            code_local_email, local_email, _ = git(
                worktree_path, "config", "--local", "--get", "user.email"
            )
            if code_local == 0 or code_local_email == 0:
                hygiene.append("per-repo user.name/user.email override present")
            hygiene = list(dict.fromkeys(hygiene))
            if hygiene:
                fail("commit_hygiene", "; ".join(hygiene))
            else:
                ok("commit_hygiene", f"{len(commits)} commit(s) use the global identity")

    current_pass_reviewers = [
        report
        for report in reviewer_reports
        if report.get("status") == "PASS"
        and (
            not reviewed_sha
            or not isinstance(report.get("sha"), str)
            or report.get("sha") == reviewed_sha
        )
    ]
    coverage_problems: list[str] = []
    if not changed or worker is None or not current_pass_reviewers:
        coverage_problems.append("not run: missing diff, worker report or current reviewer PASS report")
    else:
        expected = {norm_path(path) for path in changed}
        worker_files = worker.get("files")
        if not isinstance(worker_files, list):
            coverage_problems.append("worker report files is not a list")
        else:
            actual = {norm_path(str(path)) for path in worker_files if str(path).strip()}
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            if missing:
                coverage_problems.append("worker report missing changed files: " + ", ".join(missing))
            if extra:
                coverage_problems.append("worker report lists non-diff files: " + ", ".join(extra))
        unit_acceptance = [
            str(item) for item in (unit.get("acceptance") or []) if str(item).strip()
        ]
        for report in current_pass_reviewers:
            label = report.get("_path", "reviewer report")
            files = report.get("files")
            if not isinstance(files, list):
                coverage_problems.append(f"{label}: files is not a list")
            else:
                actual = {norm_path(str(path)) for path in files if str(path).strip()}
                missing = sorted(expected - actual)
                extra = sorted(actual - expected)
                if missing:
                    coverage_problems.append(f"{label}: files missing: " + ", ".join(missing))
                if extra:
                    coverage_problems.append(f"{label}: files outside diff: " + ", ".join(extra))
            commands = report.get("commands")
            if not isinstance(commands, list) or not commands:
                coverage_problems.append(f"{label}: no reviewer commands")
            else:
                failed = [
                    str(command.get("cmd"))
                    for command in commands
                    if not isinstance(command, dict) or command.get("exit") != 0
                ]
                if failed:
                    coverage_problems.append(f"{label}: reviewer command failed: " + ", ".join(failed))
            acceptance = report.get("acceptance")
            if not isinstance(acceptance, list) or not acceptance:
                coverage_problems.append(f"{label}: no reviewer acceptance evidence")
            else:
                not_passed = [
                    str(item.get("criterion") or "?")
                    for item in acceptance
                    if not isinstance(item, dict) or item.get("pass") is not True
                ]
                if not_passed:
                    coverage_problems.append(
                        f"{label}: reviewer acceptance not passed: " + ", ".join(not_passed)
                    )
                for criterion in unit_acceptance:
                    if not criterion_covered(criterion, acceptance):
                        coverage_problems.append(
                            f"{label}: acceptance does not cover unit criterion: {criterion}"
                        )
    if coverage_problems:
        fail("report_coverage", "; ".join(coverage_problems))
    else:
        ok(
            "report_coverage",
            f"{len(current_pass_reviewers)} reviewer PASS report(s) cover {len(changed)} changed file(s)",
        )

    required = tasklib.required_reviews(unit)
    families, same, stale = verdict_summary(unit)
    review_problems: list[str] = []
    if len(families) < required:
        review_problems.append(
            f"{len(families)}/{required} independent PASS families (got "
            f"{', '.join(families) or 'none'})"
        )
    if same:
        review_problems.append("implementer family verdict(s): " + ", ".join(same))
    # Stale PASS verdicts are history and never count toward the current SHA.
    # A unit that earns fresh independent PASSes after a fix must not fail
    # because earlier revisions also had PASSes. Only current-SHA families are
    # counted (see verdict_summary); stale entries are informational.
    if stale and len(families) < required:
        review_problems.append("verdict(s) for another SHA: " + ", ".join(stale))
    review_problems.extend(verdict_report_problems(unit, reviewer_reports))
    for report in reviewer_reports:
        # A report for an older revision is history. It must not fail a unit
        # whose current reviewed SHA has a fresh independent PASS; the skill
        # contract says a report for an older SHA never counts toward a PASS.
        report_sha = report.get("sha")
        if (
            reviewed_sha
            and isinstance(report_sha, str)
            and report_sha != reviewed_sha
        ):
            continue
        report_findings = report.get("findings", [])
        if not isinstance(report_findings, list):
            review_problems.append(
                f"{report.get('_path', 'reviewer report')}: findings is not a list"
            )
            continue
        for finding in report_findings:
            if isinstance(finding, dict) and finding.get("severity") in ("blocker", "major"):
                review_problems.append(
                    f"{report.get('_path', 'reviewer report')}: "
                    f"{finding.get('severity')} finding: {finding.get('message', '')}"
                )
    if review_problems:
        fail("review_verdicts", "; ".join(review_problems))
    else:
        ok(
            "review_verdicts",
            f"{len(families)}/{required} independent PASS families: {', '.join(families)}",
        )

    critic_mode = tasklib.critic_mode(manifest)
    if critic_mode == "off":
        ok("critic_verdicts", "critic not required (mode off)")
    elif critic_mode != "required":
        critic_reports = [report for report in reports if report.get("role") == "critic"]
        current_critic = [
            report
            for report in critic_reports
            if not reviewed_sha
            or not isinstance(report.get("sha"), str)
            or report.get("sha") == reviewed_sha
        ]
        stale_critic = [report for report in critic_reports if report not in current_critic]
        warnings: list[str] = []
        if stale_critic:
            warnings.append(f"{len(stale_critic)} stale critic report(s) ignored")
        for report in current_critic:
            errors = tasklib.validate_report(report)
            label = report.get("_path", "critic report")
            if errors:
                warnings.append(f"{label}: invalid: " + "; ".join(errors))
            elif report.get("family") == unit.get("implementer_family"):
                warnings.append(f"{label}: implementer family")
        detail = f"critic not required (mode {critic_mode}); {len(current_critic)} report(s)"
        if warnings:
            detail += "; warning: " + "; ".join(warnings)
        ok("critic_verdicts", detail)
    else:
        critic_reports = [report for report in reports if report.get("role") == "critic"]
        cfamilies, csame, cstale = verdict_summary(unit, "critic")
        critic_problems: list[str] = []
        if len(cfamilies) < 1:
            critic_problems.append(
                f"0/1 independent critic PASS (got {', '.join(cfamilies) or 'none'})"
            )
        if csame:
            critic_problems.append(
                "implementer family critic verdict(s): " + ", ".join(csame)
            )
        if cstale and not cfamilies:
            critic_problems.append("critic verdict(s) for another SHA: " + ", ".join(cstale))
        critic_problems.extend(verdict_report_problems(unit, critic_reports, "critic"))
        for report in critic_reports:
            report_sha = report.get("sha")
            if reviewed_sha and isinstance(report_sha, str) and report_sha != reviewed_sha:
                continue
            report_findings = report.get("findings", [])
            if not isinstance(report_findings, list):
                critic_problems.append(
                    f"{report.get('_path', 'critic report')}: findings is not a list"
                )
                continue
            for finding in report_findings:
                if isinstance(finding, dict) and finding.get("severity") in ("blocker", "major"):
                    critic_problems.append(
                        f"{report.get('_path', 'critic report')}: "
                        f"{finding.get('severity')} finding: {finding.get('message', '')}"
                    )
        if critic_problems:
            fail("critic_verdicts", "; ".join(critic_problems))
        else:
            ok(
                "critic_verdicts",
                f"1/1 independent critic PASS: {', '.join(cfamilies)}",
            )

    evidence_problems: list[str] = []
    if worker is None:
        evidence_problems.append("no worker report")
    else:
        commands = worker.get("commands", [])
        acceptance = worker.get("acceptance", [])
        if not isinstance(commands, list):
            evidence_problems.append("worker report commands is not a list")
            commands = []
        if not isinstance(acceptance, list):
            evidence_problems.append("worker report acceptance is not a list")
            acceptance = []
        if not commands:
            evidence_problems.append("worker report has no commands")
        for command in commands:
            if not isinstance(command, dict) or command.get("exit") != 0:
                detail = command.get("cmd", "?") if isinstance(command, dict) else "?"
                exit_code = command.get("exit", "?") if isinstance(command, dict) else "?"
                evidence_problems.append(
                    f"worker command failed: {detail} exit {exit_code}"
                )
        if not acceptance:
            evidence_problems.append("worker report has no acceptance items")
        for item in acceptance:
            if not isinstance(item, dict) or item.get("pass") is not True:
                criterion = item.get("criterion", "?") if isinstance(item, dict) else "?"
                evidence_problems.append(
                    f"worker acceptance not passed: {criterion}"
                )
    if evidence_problems:
        fail("worker_evidence", "; ".join(evidence_problems))
    else:
        ok("worker_evidence", "worker commands exit 0 and acceptance passed")

    policy_value = manifest.get("policy", {})
    policy = policy_value.get("name") if isinstance(policy_value, dict) else None
    if policy == "default":
        problems = []
        approvals = manifest.get("approvals", [])
        model = unit.get("model")
        tier = tasklib.model_tier(model) if model else None
        if tier in (2, 3):
            need = f"tier {tier}"
            if not any(need in str(a.get("scope", "")).lower() for a in approvals):
                problems.append(f"unit model {model} is tier {tier} without a recorded {need} approval")
        for index, call in enumerate(manifest.get("calls", [])):
            if not isinstance(call, dict):
                continue
            if call.get("unit") == uid and call.get("tier") in (2, 3):
                need = f"tier {call.get('tier')}"
                if not any(need in str(a.get("scope", "")).lower() for a in approvals):
                    problems.append(f"call {index} ({call.get('role')}) is tier {call.get('tier')} without a recorded {need} approval")
        if problems:
            fail("tier_policy", "; ".join(problems))
        else:
            ok("tier_policy", "no paid tier used without owner approval")
    elif policy != "tier2-only":
        ok("tier_policy", f"policy is {policy}, tier policy not enforced")
    else:
        problems: list[str] = []
        model = unit.get("model")
        if not model:
            problems.append("unit model missing")
        elif tasklib.model_tier(model) != 2:
            problems.append(f"unit model {model} is tier {tasklib.model_tier(model)}")
        calls = manifest.get("calls", [])
        if not isinstance(calls, list):
            problems.append("calls is not a list")
            calls = []
        for index, call in enumerate(calls):
            if not isinstance(call, dict):
                problems.append(f"call {index} is not an object")
                continue
            if call.get("unit") == uid and call.get("tier") != 2:
                problems.append(
                    f"call {index} ({call.get('role')}) is tier {call.get('tier')}"
                )
        if problems:
            fail("tier_policy", "; ".join(problems))
        else:
            ok("tier_policy", "unit model and all unit calls are tier 2")

    return checks, findings, unit
