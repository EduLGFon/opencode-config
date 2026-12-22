#!/usr/bin/env python3
"""Gate path, secret, verdict and report helpers."""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from pathlib import Path, PurePosixPath

import tasklib

LOCK_DIR = Path("/tmp/opencode/orchestrate")
SECRET_ALLOW = {".env.example", ".env.sample", ".env.template"}
SECRET_PATH_PATTERNS = (
    ".env*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    ".npmrc",
    ".pypirc",
    "credentials.*",
    "service-account*.json",
)

SECRET_LINE_PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github-token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("sk-token", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    (
        "credential-assignment",
        re.compile(
            r"(?i)(?<![\w.-])(api[_-]?key|secret|token|password|passwd|pwd)\b"
            r"\s*[:=]\s*(?:['\"]([^'\"]{8,})['\"]|([^\s'\"#;,]{8,}))"
        ),
    ),
)
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
PLACEHOLDERS = (
    "$",
    "{{",
    "<",
    "os.",
    "process.env",
    "env.",
    "getenv",
    "none",
    "null",
    "changeme",
    "example",
    "redacted",
)


def run(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd, text=True, capture_output=True, timeout=timeout, check=False
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, "", str(error)


def git(cwd: Path | str, *args: str) -> tuple[int, str, str]:
    return run(["git", "-C", str(cwd), *args])


def norm_path(value: str) -> str:
    value = value.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.rstrip("/")


def path_in_scope(path: str, owned: str) -> bool:
    """True when path is the owned file, inside an owned directory, or matches a glob."""
    path = norm_path(path)
    owned = norm_path(owned)
    if not owned:
        return False
    if not any(char in owned for char in "*?["):
        return path == owned or path.startswith(owned + "/")
    if owned.endswith("/**"):
        prefix = owned[:-3].rstrip("/")
        candidates = (path, path.rsplit("/", 1)[0] if "/" in path else "")
        return any(item == prefix or item.startswith(prefix + "/") for item in candidates)
    return PurePosixPath(path).match(owned)


def secret_path_label(path: str) -> str | None:
    name = norm_path(path).rsplit("/", 1)[-1].lower()
    if name in SECRET_ALLOW:
        return None
    for pattern in SECRET_PATH_PATTERNS:
        if fnmatch.fnmatchcase(name, pattern):
            return pattern
    return None


def line_label(line: str) -> str | None:
    for label, pattern in SECRET_LINE_PATTERNS:
        match = pattern.search(line)
        if not match:
            continue
        if label == "credential-assignment":
            value = next((group for group in match.groups()[1:] if group), "").strip().lower()
            if value.startswith(PLACEHOLDERS):
                continue
            if any(char in value for char in "()"):
                continue
            if value.startswith(("self.", "this.")):
                continue
        return label
    return None


def added_lines(diff_text: str):
    current: str | None = None
    new_line = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            current = None
            continue
        hunk = HUNK_RE.match(line)
        if hunk:
            in_hunk = True
            new_line = int(hunk.group(1))
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                value = line[4:].strip()
                current = None if value == "/dev/null" else value
            continue
        if current is None:
            continue
        if line.startswith("+"):
            yield current, new_line, line[1:]
            new_line += 1
        elif line.startswith(" "):
            new_line += 1


def load_reports(slug: str, unit: dict) -> tuple[list[dict], list[str]]:
    reports: list[dict] = []
    missing: list[str] = []
    relpaths = unit.get("reports", [])
    if not isinstance(relpaths, list):
        return reports, ["reports is not a list"]
    for relative in relpaths:
        if not isinstance(relative, str):
            missing.append(repr(relative))
            continue
        path = tasklib.task_dir(slug) / relative
        if not path.is_file():
            missing.append(str(relative))
            continue
        try:
            report = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            missing.append(str(relative))
            continue
        if isinstance(report, dict):
            report = {**report, "_path": str(relative)}
            reports.append(report)
    return reports, missing


def latest_role(reports: list[dict], role: str) -> dict | None:
    found = None
    for report in reports:
        if report.get("role") == role:
            found = report
    return found


def valid_sha(value) -> bool:
    """Only a 7-40 lowercase hex string may reach a git revision argument."""
    return value is not None and tasklib.SHA_RE.fullmatch(str(value)) is not None


def verdicts(unit: dict, role: str = "reviewer") -> list[dict]:
    return tasklib.unit_verdicts(unit, role)


def counted_verdicts(unit: dict, role: str = "reviewer") -> list[tuple[str, object]]:
    """PASS verdicts from independent families pinned to the reviewed SHA."""
    implementer = unit.get("implementer_family")
    reviewed = unit.get("reviewed_sha")
    result: list[tuple[str, object]] = []
    for verdict in verdicts(unit, role):
        if verdict.get("verdict") != "PASS":
            continue
        family = tasklib.model_family(verdict.get("model")) or verdict.get("family")
        if not family:
            continue
        if implementer and family == implementer:
            continue
        if not reviewed or verdict.get("sha") != reviewed:
            continue
        result.append((str(family), verdict.get("sha")))
    return result


def verdict_summary(unit: dict, role: str = "reviewer") -> tuple[list[str], list[str], list[str]]:
    """Return (independent families, same-family families, stale-sha families)."""
    implementer = unit.get("implementer_family")
    reviewed = unit.get("reviewed_sha")
    families: list[str] = []
    same: list[str] = []
    stale: list[str] = []
    for verdict in verdicts(unit, role):
        if verdict.get("verdict") != "PASS":
            continue
        family = tasklib.model_family(verdict.get("model")) or verdict.get("family")
        if not family:
            continue
        if implementer and family == implementer:
            same.append(str(family))
            continue
        if not reviewed or verdict.get("sha") != reviewed:
            stale.append(f"{family}@{verdict.get('sha')}")
            continue
        if family not in families:
            families.append(str(family))
    return families, same, stale


def normalize_criterion(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def criterion_covered(criterion: str, items: list) -> bool:
    target = normalize_criterion(criterion)
    if not target:
        return True
    target_tokens = set(target.split())
    for item in items:
        if not isinstance(item, dict):
            continue
        candidate = normalize_criterion(
            str(item.get("criterion") or "") + " " + str(item.get("evidence") or "")
        )
        if not candidate:
            continue
        if target in candidate or candidate in target:
            return True
        candidate_tokens = set(candidate.split())
        if target_tokens and len(target_tokens & candidate_tokens) / len(target_tokens) >= 0.6:
            return True
    return False


def verdict_report_problems(
    unit: dict, role_reports: list[dict], role: str = "reviewer"
) -> list[str]:
    """Every counted PASS verdict must have an ingested PASS report with the same family and SHA."""
    supported = {
        (report.get("family"), report.get("sha"))
        for report in role_reports
        if report.get("status") == "PASS"
    }
    problems: list[str] = []
    seen: set[tuple[str, object]] = set()
    for family, sha in counted_verdicts(unit, role):
        if (family, sha) in supported or (family, sha) in seen:
            continue
        seen.add((family, sha))
        problems.append(f"verdict {family}@{sha} has no matching PASS {role} report")
    return problems
