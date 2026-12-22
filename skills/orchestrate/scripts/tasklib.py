#!/usr/bin/env python3
"""Shared task manifest, report schema and accounting helpers.

Standard library only. Every tool in this directory imports this module so the
manifest and report contracts stay in one place.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import roles

SKILL_DIR = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("ORCHESTRATE_ROOT", "/tmp/opencode/orchestrate"))

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
RATE_RE = re.compile(r"429|rate.?limit|quota|too many requests|resource_exhausted", re.I)

SCHEMA_VERSION = 2
POLICIES = {"default", "tier2-only"}
CRITIC_MODES = {"required", "advisory", "off"}
STATES = {
    "planned",
    "ready",
    "running",
    "review_ready",
    "reviewing",
    "critiquing",
    "changes_requested",
    "passed",
    "blocked",
    "noop",
    "merged",
    "discarded",
}
ACTIVE_STATES = {
    "ready",
    "running",
    "review_ready",
    "reviewing",
    "critiquing",
    "changes_requested",
}
TERMINAL_STATES = {"merged", "blocked", "noop", "discarded"}
EFFORT_MINUTES = {"low": 15, "medium": 30, "high": 60, "xhigh": 60, "max": 90}
RISK_REVIEWS = {"normal": 1, "security": 2, "persistent-data": 2, "public-api": 2}
RATE_COOLDOWN_MIN = 10
FANOUT_WARN = 2
ROLES = roles.ROLES
REPORT_STATUSES = roles.REPORT_STATUSES
SEVERITIES = set(roles.SEVERITIES)
VERDICT_ROLES = roles.VERDICT_ROLES

_MODEL_CACHE: tuple[dict[str, int], dict[str, tuple[float, float]]] | None = None
_FREE_TWIN_CACHE: dict[str, str | None] | None = None


# --------------------------------------------------------------------------- time


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def minutes_since(value: str | None, at: datetime | None = None) -> float | None:
    start = parse_time(value)
    if start is None:
        return None
    end = at or datetime.now(timezone.utc)
    return max(0.0, (end - start).total_seconds() / 60.0)


# ------------------------------------------------------------------------- paths


def task_dir(slug: str) -> Path:
    if not SLUG_RE.match(slug):
        raise ValueError(f"invalid task slug: {slug!r}")
    return ROOT / slug


def manifest_path(slug: str) -> Path:
    return task_dir(slug) / "task.json"


def reports_dir(slug: str) -> Path:
    return task_dir(slug) / "reports"


def briefs_dir(slug: str) -> Path:
    return task_dir(slug) / "briefs"


def evidence_dir(slug: str) -> Path:
    return task_dir(slug) / "evidence"


def ensure_dirs(slug: str) -> None:
    for path in (task_dir(slug), reports_dir(slug), briefs_dir(slug), evidence_dir(slug)):
        path.mkdir(parents=True, exist_ok=True)


def migrate_manifest(manifest: dict) -> dict:
    """Normalize a v1 manifest to the current schema in memory.

    v1 kept reviewer verdicts under unit.reviewer_verdicts and had no critic
    policy. v2 uses one role-tagged verdicts list and an explicit policy.critic;
    missing critic policy maps to off for old tasks so resumed work is not
    retroactively blocked.
    """
    if not isinstance(manifest, dict):
        return manifest
    if manifest.get("version") == SCHEMA_VERSION:
        return manifest
    manifest["version"] = SCHEMA_VERSION
    policy = manifest.setdefault("policy", {})
    if isinstance(policy, dict) and "critic" not in policy:
        policy["critic"] = "off"
    units = manifest.get("units")
    if isinstance(units, dict):
        for unit in units.values():
            if not isinstance(unit, dict):
                continue
            verdicts = unit.get("verdicts")
            if not isinstance(verdicts, list):
                verdicts = []
            legacy = unit.pop("reviewer_verdicts", None)
            if isinstance(legacy, list):
                for entry in legacy:
                    if isinstance(entry, dict):
                        verdicts.append({"role": "reviewer", **entry})
            unit["verdicts"] = verdicts
            unit.setdefault("critic_sessions", [])
    return manifest


def load(slug: str) -> dict:
    path = manifest_path(slug)
    if not path.exists():
        raise FileNotFoundError(f"no manifest for {slug}: {path}")
    return migrate_manifest(json.loads(path.read_text()))


def save(slug: str, manifest: dict) -> None:
    manifest["updated_at"] = now()
    path = manifest_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".task.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append_event(slug: str, event: dict) -> None:
    ensure_dirs(slug)
    payload = {"at": now(), **event}
    with (task_dir(slug) / "events.jsonl").open("a") as handle:
        handle.write(json.dumps(payload) + "\n")


# ---------------------------------------------------------------------- manifest


def new_manifest(
    task: str,
    repo: str,
    ref: str,
    policy: str = "default",
    budget_usd: float | None = None,
    start_sha: str | None = None,
    critic: str = "required",
    quest: dict | None = None,
) -> dict:
    if not SLUG_RE.match(task):
        raise ValueError(f"invalid task slug: {task!r}")
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {sorted(POLICIES)}")
    if critic not in CRITIC_MODES:
        raise ValueError(f"critic must be one of {sorted(CRITIC_MODES)}")
    if budget_usd is not None and budget_usd < 0:
        raise ValueError("budget must be >= 0")
    manifest = {
        "version": SCHEMA_VERSION,
        "task": task,
        "created_at": now(),
        "updated_at": now(),
        "target": {
            "repo": str(Path(repo).expanduser().resolve()),
            "ref": ref,
            "start_sha": start_sha,
        },
        "policy": {
            "name": policy,
            "max_tier": 2 if policy == "tier2-only" else 1,
            "allow_free": policy != "tier2-only",
            "critic": critic,
        },
        "budget": {"limit_usd": budget_usd, "spent_usd": 0.0},
        "approvals": [],
        "contracts": [],
        "units": {},
        "calls": [],
    }
    if isinstance(quest, dict):
        manifest["quest"] = {
            "id": str(quest.get("id") or ""),
            "program": str(quest.get("program") or ""),
            "spec": str(quest.get("spec") or ""),
            "objective": str(quest.get("objective") or ""),
        }
    return manifest


def unit_template(uid: str, objective: str, owned_paths: list[str], **fields) -> dict:
    unit = {
        "id": uid,
        "objective": objective,
        "worktree": None,
        "branch": None,
        "base_sha": None,
        "depends_on": [],
        "owned_paths": list(owned_paths),
        "contracts": [],
        "resource_isolation": "",
        "context": "",
        "acceptance": [],
        "effort": "medium",
        "risk": "normal",
        "state": "planned",
        "attempts": 0,
        "model": None,
        "implementer_family": None,
        "session": None,
        "reviewer_sessions": [],
        "critic_sessions": [],
        "pipeline_sessions": [],
        "worker_sha": None,
        "reviewed_sha": None,
        "merge_sha": None,
        "verdicts": [],
        "reports": [],
        "stall_retries": 0,
        "stalls": [],
        "started_at": None,
        "ended_at": None,
        "note": "",
        "follow_ups": [],
    }
    unit.update(fields)
    return unit


def required_reviews(unit: dict) -> int:
    return RISK_REVIEWS.get(unit.get("risk", "normal"), 1)


def unit_verdicts(unit: dict, role: str | None = None) -> list[dict]:
    """Role-tagged verdicts, with read compatibility for v1 reviewer_verdicts."""
    values: list[dict] = []
    raw = unit.get("verdicts")
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            entry_role = entry.get("role") or "reviewer"
            if role is None or entry_role == role:
                values.append(entry)
    if role in (None, "reviewer"):
        legacy = unit.get("reviewer_verdicts")
        if isinstance(legacy, list):
            for entry in legacy:
                if isinstance(entry, dict):
                    values.append(entry)
    return values


def approved_verdict_families(unit: dict, role: str = "reviewer") -> list[str]:
    """Independent PASS families for one verdict role on the current SHA."""
    implementer = unit.get("implementer_family")
    current_sha = unit.get("worker_sha") or unit.get("reviewed_sha")
    families: list[str] = []
    for verdict in unit_verdicts(unit, role):
        family = model_family(verdict.get("model")) or verdict.get("family")
        if verdict.get("verdict") != "PASS" or not family:
            continue
        if implementer and family == implementer:
            continue
        if current_sha and verdict.get("sha") != current_sha:
            continue
        if family not in families:
            families.append(family)
    return families


def approved_review_families(unit: dict) -> list[str]:
    return approved_verdict_families(unit, "reviewer")


def approved_critic_families(unit: dict) -> list[str]:
    return approved_verdict_families(unit, "critic")


def critic_mode(manifest: dict) -> str:
    policy = manifest.get("policy") or {}
    mode = policy.get("critic") if isinstance(policy, dict) else None
    return mode if mode in CRITIC_MODES else "off"


def critic_satisfied(manifest: dict, unit: dict) -> bool:
    if critic_mode(manifest) != "required":
        return True
    return bool(approved_critic_families(unit))


# ---------------------------------------------------------------------- models


def _model_tables() -> tuple[dict[str, int], dict[str, tuple[float, float]]]:
    global _MODEL_CACHE
    if _MODEL_CACHE is not None:
        return _MODEL_CACHE
    tiers: dict[str, int] = {}
    prices: dict[str, tuple[float, float]] = {}
    section: int | None = None
    path = SKILL_DIR / "references" / "models.md"
    for line in path.read_text().splitlines():
        header = re.match(r"^## Tier (\d)", line)
        if header:
            section = int(header.group(1))
            continue
        if section is None:
            continue
        priced = re.match(
            r"^\| `([^`]+)` \| [^|]+ \| [^|]+ \| ([\d.]+) / ([\d.]+) \|$", line
        )
        if priced:
            name = priced.group(1)
            tiers[name] = section
            prices[name] = (float(priced.group(2)), float(priced.group(3)))
            continue
        free = re.match(r"^\| `([^`]+)` \| [^|]+ \| [^|]+ \|$", line)
        if free:
            name = free.group(1)
            tiers.setdefault(name, section)
            prices.setdefault(name, (0.0, 0.0))
    _MODEL_CACHE = (tiers, prices)
    return _MODEL_CACHE


def model_base(model: str | None) -> str:
    if not model:
        return ""
    return model.split("#", 1)[0].rsplit("/", 1)[-1]


def model_tier(model: str | None) -> int | None:
    return _model_tables()[0].get(model_base(model))


def price_for(model: str | None) -> tuple[float, float]:
    return _model_tables()[1].get(model_base(model), (0.0, 0.0))


def cost_usd(model: str | None, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = price_for(model)
    return round((tokens_in / 1_000_000) * price_in + (tokens_out / 1_000_000) * price_out, 6)


_MODEL_DETAIL_CACHE: dict[str, dict] | None = None


def _model_details() -> dict[str, dict]:
    """Parse tier, family and variants for every model in models.md.

    Keyed by model base (the part after the provider). Markdown is the single
    source of truth; this parser keeps the selector and the docs from drifting.
    """
    global _MODEL_DETAIL_CACHE
    if _MODEL_DETAIL_CACHE is not None:
        return _MODEL_DETAIL_CACHE
    details: dict[str, dict] = {}
    section: int | None = None
    order = 0
    path = SKILL_DIR / "references" / "models.md"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        _MODEL_DETAIL_CACHE = details
        return details
    for line in lines:
        header = re.match(r"^## Tier (\d)", line)
        if header:
            section = int(header.group(1))
            continue
        if section is None or line.startswith("| ---") or not line.startswith("| "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        match = re.fullmatch(r"`([^`]+)`", cells[0])
        if not match:
            continue
        name = match.group(1)
        variants = [item.strip() for item in cells[2].split(",") if item.strip()]
        if variants == ["none"]:
            variants = []
        price: tuple[float, float] = (0.0, 0.0)
        if len(cells) >= 4:
            priced = re.match(r"([\d.]+) / ([\d.]+)", cells[3])
            if priced:
                price = (float(priced.group(1)), float(priced.group(2)))
        details[name] = {
            "tier": section,
            "family": cells[1],
            "variants": variants,
            "price": price,
            "order": order,
        }
        order += 1
    _MODEL_DETAIL_CACHE = details
    return details


def model_family(model: str | None) -> str | None:
    entry = _model_details().get(model_base(model))
    return entry["family"] if entry else None


def model_variants(model: str | None) -> list[str]:
    entry = _model_details().get(model_base(model))
    return list(entry["variants"]) if entry else []


def model_provider(model: str | None) -> str:
    return "opencode" if model_tier(model) == 0 else "opencode-go"


def model_ref(base: str, variant: str | None = None) -> str:
    provider = model_provider(base)
    suffix = f"#{variant}" if variant and variant != "none" else ""
    return f"{provider}/{base}{suffix}"


def reviewer_candidates(
    implementer_family: str | None,
    policy: str,
    exclude_families: list[str] | None = None,
) -> list[dict]:
    """Independent reviewer models in policy order.

    default: tier 0 then tier 1. tier2-only: tier 2 only. Never tier 3.
    Prefers the lowest adequate variant (low, else the first listed).
    """
    allowed = {2} if policy == "tier2-only" else {0, 1}
    skip = set(exclude_families or [])
    if implementer_family:
        skip.add(implementer_family)
    candidates: list[dict] = []
    for base, entry in sorted(
        _model_details().items(), key=lambda item: (item[1]["tier"], item[1]["order"])
    ):
        if entry["tier"] not in allowed or entry["family"] in skip:
            continue
        variants = entry["variants"]
        variant = "low" if "low" in variants else (variants[0] if variants else "none")
        candidates.append(
            {
                "model": model_ref(base, variant),
                "base": base,
                "family": entry["family"],
                "tier": entry["tier"],
                "variant": variant,
            }
        )
    return candidates


def next_variant(model: str | None) -> str | None:
    """Next variant up for escalation, or None when the model is exhausted."""
    base = model_base(model)
    variants = model_variants(model)
    if not variants:
        return None
    current = model.split("#", 1)[1] if model and "#" in model else None
    if current in variants:
        index = variants.index(current) + 1
    else:
        index = 0
    if index >= len(variants):
        return None
    return model_ref(base, variants[index])


def free_twins() -> dict[str, str | None]:
    """Free-model fallback per model base, from the Free twins table in models.md.

    Value is the twin base, or None when the row says there is no free twin.
    """
    global _FREE_TWIN_CACHE
    if _FREE_TWIN_CACHE is not None:
        return _FREE_TWIN_CACHE
    twins: dict[str, str | None] = {}
    in_table = False
    path = SKILL_DIR / "references" / "models.md"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        _FREE_TWIN_CACHE = twins
        return twins
    for line in lines:
        if line.startswith("## Free twins"):
            in_table = True
            continue
        if in_table and line.startswith("## "):
            break
        if not in_table:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2 or line.startswith("| ---"):
            continue
        if re.sub(r"`[^`]+`", "", cells[0]).strip(" -"):
            continue
        left = re.search(r"`([^`]+)`", cells[0])
        if not left:
            continue
        if cells[1].lstrip().lower().startswith("none"):
            twins[model_base(left.group(1))] = None
            continue
        right = re.search(r"`([^`]+)`", cells[1])
        twins[model_base(left.group(1))] = (
            model_base(right.group(1)) if right else None
        )
    _FREE_TWIN_CACHE = twins
    return twins


def suggest_fallback(model: str | None, policy: str) -> str:
    """One-line model-fallback suggestion for a rate-limited model."""
    base = model_base(model) if model else "unknown model"
    twin = free_twins().get(base)
    if policy == "tier2-only":
        return (
            f"{base or 'unknown model'} is rate limited: retry once, then switch to "
            "another tier-2 family (see references/models.md); never fall back to a "
            "free tier or tier 3."
        )
    if twin and twin != base:
        return (
            f"{base} is rate limited: retry once with the same model and variant, "
            f"then switch to the free twin {twin}. A paid tier only with a recorded "
            "owner approval (see references/models.md); otherwise mark the unit "
            "blocked and ask the owner."
        )
    return (
        f"{base} is rate limited: retry once with the same model and variant, then "
        "switch to the free twin. A paid tier only with a recorded owner approval "
        "(see references/models.md); otherwise mark the unit blocked and ask the owner."
    )


def active_model_fanout(manifest: dict) -> list[dict]:
    """Active units sharing one model base, grouped for rate-limit risk.

    Returns [{model, units}] for bases used by FANOUT_WARN or more active units.
    """
    groups: dict[str, list[str]] = {}
    for uid, unit in (manifest.get("units") or {}).items():
        if unit.get("state") not in ACTIVE_STATES:
            continue
        model = unit.get("model")
        if not model:
            continue
        groups.setdefault(model_base(model), []).append(uid)
    return [
        {"model": base, "units": sorted(uids)}
        for base, uids in sorted(groups.items())
        if len(uids) >= FANOUT_WARN
    ]


def rate_cooldowns(
    manifest: dict,
    window_min: int = 30,
    cooldown_min: int = RATE_COOLDOWN_MIN,
    at: datetime | None = None,
) -> list[dict]:
    """Per-model rate-limit state: error count, last hit and cooldown expiry."""
    now = at or datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=window_min)
    hits: dict[str, list[str]] = {}
    for call in manifest.get("calls", []):
        error = call.get("error")
        if not error or not RATE_RE.search(str(error)):
            continue
        called_at = parse_time(call.get("at"))
        if called_at and called_at < cutoff:
            continue
        key = call.get("model") or "unknown"
        hits.setdefault(key, []).append(call.get("at"))
    result = []
    for model, stamps in sorted(hits.items()):
        last = max(s for s in stamps if s) if stamps else None
        parsed = parse_time(last) if last else None
        until = (
            (parsed + timedelta(minutes=cooldown_min)).isoformat(timespec="seconds").replace(
                "+00:00", "Z"
            )
            if parsed
            else None
        )
        cooling = bool(parsed and parsed + timedelta(minutes=cooldown_min) > now)
        result.append(
            {
                "model": model,
                "count": len(stamps),
                "last": last,
                "cooldown_until": until,
                "cooling": cooling,
            }
        )
    return result


# ------------------------------------------------------------------- validation


def path_overlap(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        value = value.strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        return value.rstrip("/")

    left, right = norm(left), norm(right)
    wildcard = min(
        [i for i in (left.find("*"), left.find("?"), left.find("[")) if i >= 0],
        default=len(left),
    )
    left_prefix = left[:wildcard].rstrip("/")
    wildcard = min(
        [i for i in (right.find("*"), right.find("?"), right.find("[")) if i >= 0],
        default=len(right),
    )
    right_prefix = right[:wildcard].rstrip("/")
    if left == right:
        return True
    return (
        left.startswith(right + "/")
        or right.startswith(left + "/")
        or (left_prefix and right_prefix and (
            left_prefix == right_prefix
            or left_prefix.startswith(right_prefix + "/")
            or right_prefix.startswith(left_prefix + "/")
        ))
    )


def _cycles(units: dict) -> list[list[str]]:
    found: list[list[str]] = []
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(uid: str) -> None:
        state[uid] = 1
        stack.append(uid)
        for dep in units[uid].get("depends_on", []):
            if state.get(dep) == 1:
                start = stack.index(dep)
                found.append(stack[start:] + [dep])
            elif state.get(dep, 0) == 0 and dep in units:
                visit(dep)
        stack.pop()
        state[uid] = 2

    for uid in units:
        if state.get(uid, 0) == 0:
            visit(uid)
    return found


def validate_manifest(manifest: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    if manifest.get("version") not in (1, SCHEMA_VERSION):
        errors.append(f"version must be 1 or {SCHEMA_VERSION}")
    if not SLUG_RE.match(str(manifest.get("task", ""))):
        errors.append("task slug is invalid")
    policy_obj = manifest.get("policy") if isinstance(manifest.get("policy"), dict) else {}
    policy = policy_obj.get("name")
    if policy not in POLICIES:
        errors.append(f"policy.name must be one of {sorted(POLICIES)}")
    critic = policy_obj.get("critic", "off" if manifest.get("version") == 1 else "required")
    if critic not in CRITIC_MODES:
        errors.append(f"policy.critic must be one of {sorted(CRITIC_MODES)}")
    quest = manifest.get("quest")
    if quest is not None and not isinstance(quest, dict):
        errors.append("quest must be an object when present")
    target = manifest.get("target", {})
    if not target.get("repo") or not target.get("ref"):
        errors.append("target.repo and target.ref are required")
    start_sha = target.get("start_sha")
    if start_sha and not SHA_RE.match(str(start_sha)):
        errors.append("target.start_sha is not a SHA")

    units = manifest.get("units")
    if not isinstance(units, dict) or not units:
        errors.append("units must be a non-empty object")
        units = {}

    for uid, unit in units.items():
        prefix = f"unit {uid}"
        if unit.get("id") != uid:
            errors.append(f"{prefix}: id does not match its key")
        if not unit.get("objective"):
            errors.append(f"{prefix}: objective is required")
        if unit.get("state") not in STATES:
            errors.append(f"{prefix}: invalid state {unit.get('state')!r}")
        if unit.get("effort") not in EFFORT_MINUTES:
            errors.append(f"{prefix}: invalid effort {unit.get('effort')!r}")
        if unit.get("risk") not in RISK_REVIEWS:
            errors.append(f"{prefix}: invalid risk {unit.get('risk')!r}")
        if not isinstance(unit.get("owned_paths"), list) or not unit.get("owned_paths"):
            errors.append(f"{prefix}: owned_paths must be a non-empty list")
        for key in ("reviewer_sessions", "critic_sessions", "pipeline_sessions", "verdicts"):
            if unit.get(key) is not None and not isinstance(unit.get(key), list):
                errors.append(f"{prefix}: {key} must be a list")
        if "reviewer_verdicts" in unit and not isinstance(unit.get("reviewer_verdicts"), list):
            errors.append(f"{prefix}: reviewer_verdicts must be a list")
        for dep in unit.get("depends_on", []):
            if dep == uid:
                errors.append(f"{prefix}: depends on itself")
            elif dep not in units:
                errors.append(f"{prefix}: unknown dependency {dep!r}")
        if unit.get("state") == "merged":
            if not unit.get("merge_sha") or not SHA_RE.match(str(unit["merge_sha"])):
                errors.append(f"{prefix}: merged unit needs merge_sha")
            if not unit.get("reviewed_sha"):
                errors.append(f"{prefix}: merged unit needs reviewed_sha")
            if critic == "required" and not approved_critic_families(unit):
                errors.append(f"{prefix}: merged unit needs an independent critic PASS")
        if policy == "tier2-only":
            value = unit.get("model")
            if value and model_tier(value) not in (None, 2):
                errors.append(
                    f"{prefix}: model {value!r} is tier {model_tier(value)}, policy is tier2-only"
                )
        elif policy == "default":
            value = unit.get("model")
            tier = model_tier(value) if value else None
            if tier in (2, 3):
                scope_need = f"tier {tier}"
                if not any(scope_need in str(a.get("scope", "")).lower() for a in manifest.get("approvals", [])):
                    warnings.append(
                        f"{prefix}: model {value!r} is tier {tier} without a recorded {scope_need} approval"
                    )

    ids = list(units)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            if units[left].get("state") in TERMINAL_STATES or units[right].get("state") in TERMINAL_STATES:
                continue
            for lpath in units[left].get("owned_paths", []):
                for rpath in units[right].get("owned_paths", []):
                    if path_overlap(lpath, rpath):
                        errors.append(
                            f"owned path overlap: {left}:{lpath} and {right}:{rpath}"
                        )

    for cycle in _cycles(units):
        errors.append("dependency cycle: " + " -> ".join(cycle))

    calls = manifest.get("calls", [])
    if not isinstance(calls, list):
        errors.append("calls must be a list")
        calls = []
    for index, call in enumerate(calls):
        prefix = f"call {index}"
        if call.get("unit") and call.get("unit") not in units:
            errors.append(f"{prefix}: unknown unit {call.get('unit')!r}")
        if call.get("role") not in ROLES:
            errors.append(f"{prefix}: invalid role {call.get('role')!r}")
        tier = call.get("tier")
        if not isinstance(tier, int) or tier not in (0, 1, 2, 3):
            errors.append(f"{prefix}: tier must be 0-3")
        elif policy == "tier2-only" and tier != 2:
            errors.append(f"{prefix}: tier {tier} violates tier2-only")
        if tier in (2, 3):
            scope_need = f"tier {tier}"
            if not any(scope_need in str(a.get("scope", "")).lower() for a in manifest.get("approvals", [])):
                if policy == "tier2-only" and tier == 2:
                    pass
                else:
                    warnings.append(f"{prefix}: tier {tier} call without a recorded {scope_need} approval")

    budget = manifest.get("budget", {})
    limit = budget.get("limit_usd")
    spent = budget.get("spent_usd", 0.0)
    if not isinstance(spent, (int, float)) or spent < 0:
        errors.append("budget.spent_usd must be >= 0")
    if limit is not None and spent > float(limit) + 1e-9:
        errors.append(f"budget exceeded: spent {spent:.6f} > limit {limit}")

    return errors, warnings


def validate_report(report: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, dict):
        return ["report must be a JSON object"]
    if report.get("version") != 1:
        errors.append("version must be 1")
    role = report.get("role")
    if role not in ROLES:
        return errors + [f"role must be one of {sorted(ROLES)}"]
    spec = roles.ROLE_SPECS[role]
    if not report.get("unit"):
        errors.append("unit is required")
    if report.get("status") not in REPORT_STATUSES[role]:
        errors.append(f"status for {role} must be one of {sorted(REPORT_STATUSES[role])}")
    sha = report.get("sha")
    if sha is not None and not SHA_RE.match(str(sha)):
        errors.append("sha must be null or 7-40 lowercase hex characters")
    if "files" not in report:
        errors.append("files is required")
    for key in ("files", "commands", "acceptance", "findings"):
        if key in report and not isinstance(report[key], list):
            errors.append(f"{key} must be a list")
    if spec.findings_required and "findings" not in report:
        errors.append(f"{role} reports need a findings list")
    for command in report.get("commands", []):
        if not isinstance(command, dict) or not command.get("cmd"):
            errors.append("each command needs a cmd")
        elif not isinstance(command.get("exit"), int):
            errors.append(f"command has no integer exit: {command.get('cmd')!r}")
    for item in report.get("acceptance", []):
        if not isinstance(item, dict) or not item.get("criterion"):
            errors.append("each acceptance item needs a criterion")
        elif not isinstance(item.get("pass"), bool):
            errors.append(f"acceptance item has no boolean pass: {item.get('criterion')!r}")
    findings = report.get("findings", [])
    for finding in findings if isinstance(findings, list) else []:
        if not isinstance(finding, dict):
            errors.append("each finding must be an object")
            continue
        if finding.get("severity") not in SEVERITIES:
            errors.append(f"invalid finding severity: {finding.get('severity')!r}")
        if not finding.get("message"):
            errors.append("each finding needs a message")
        category = finding.get("category")
        if category is not None and not isinstance(category, str):
            errors.append("finding category must be a string")
    usage = report.get("usage", {})
    if usage and not isinstance(usage, dict):
        errors.append("usage must be an object")
    elif isinstance(usage, dict):
        for key in ("tokens_in", "tokens_out", "tokens_reasoning", "cache_read"):
            if not isinstance(usage.get(key, 0), int) or usage.get(key, 0) < 0:
                errors.append(f"usage.{key} must be a non-negative integer")
    if spec.family_required and not report.get("family"):
        errors.append(f"{role} reports need a family")
    if spec.commands_required and not report.get("commands"):
        errors.append(f"{role} reports need at least one command")
    if spec.acceptance_required and not report.get("acceptance"):
        errors.append(f"{role} reports need acceptance evidence")
    if role in ("worker", "utility") and report.get("status") == "DONE":
        if any(command.get("exit") != 0 for command in report.get("commands", [])):
            errors.append("DONE requires every command to exit 0")
        if not all(item.get("pass") for item in report.get("acceptance", [])):
            errors.append("DONE requires every acceptance item to pass")
    blocking = [
        finding
        for finding in (findings if isinstance(findings, list) else [])
        if isinstance(finding, dict)
        and finding.get("severity") in roles.BLOCKING_SEVERITIES
    ]
    if spec.family == "verdict":
        if report.get("status") in ("PASS", "FAIL") and not sha:
            errors.append(f"{role} PASS/FAIL reports need the reviewed SHA")
        if report.get("status") == "PASS" and blocking:
            errors.append("PASS cannot carry blocker or major findings")
        if spec.fail_requires_blocking_finding and report.get("status") == "FAIL" and not blocking:
            errors.append(f"{role} FAIL needs at least one blocker or major finding")
    return errors


# ---------------------------------------------------------------------- reports


def add_call(
    manifest: dict,
    unit: str | None,
    role: str,
    model: str | None,
    tier: int,
    outcome: str,
    session: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_reasoning: int = 0,
    cache_read: int = 0,
    error: str | None = None,
) -> dict:
    if role not in ROLES:
        raise ValueError(f"invalid role: {role!r}")
    if tier not in (0, 1, 2, 3):
        raise ValueError("tier must be 0-3")
    if manifest.get("policy", {}).get("name") == "tier2-only" and tier != 2:
        raise ValueError("tier2-only policy permits tier 2 calls only")
    if unit and unit not in manifest.get("units", {}):
        raise ValueError(f"unknown unit: {unit!r}")
    call = {
        "at": now(),
        "unit": unit,
        "role": role,
        "model": model,
        "tier": tier,
        "session": session,
        "outcome": outcome,
        "tokens_in": max(0, int(tokens_in)),
        "tokens_out": max(0, int(tokens_out)),
        "tokens_reasoning": max(0, int(tokens_reasoning)),
        "cache_read": max(0, int(cache_read)),
        "cost_usd": cost_usd(model, max(0, int(tokens_in)), max(0, int(tokens_out))),
        "error": error,
    }
    manifest.setdefault("calls", []).append(call)
    manifest.setdefault("budget", {})["spent_usd"] = round(
        float(manifest.get("budget", {}).get("spent_usd", 0.0)) + call["cost_usd"], 6
    )
    return call


def ingest_report(slug: str, report: dict, source: str | None = None) -> dict:
    errors = validate_report(report)
    if errors:
        raise ValueError("invalid report:\n- " + "\n- ".join(errors))
    manifest = load(slug)
    unit_id = report["unit"]
    unit = manifest.get("units", {}).get(unit_id)
    if unit is None:
        raise ValueError(f"unknown unit: {unit_id!r}")

    ensure_dirs(slug)
    stamp = now().replace(":", "").replace("-", "")
    sequence = len(unit.get("reports", [])) + 1
    filename = f"{unit_id}-{report['role']}-{stamp}-{sequence:02d}.json"
    path = reports_dir(slug) / filename
    path.write_text(json.dumps(report, indent=2) + "\n")
    unit.setdefault("reports", []).append(str(path.relative_to(task_dir(slug))))
    if source:
        report = {**report, "source": source}

    model = report.get("model") or unit.get("model")
    tier = report.get("tier")
    if tier is None:
        tier = model_tier(model) if model else 0
    add_call(
        manifest,
        unit_id,
        report["role"],
        model,
        int(tier),
        report["status"],
        session=report.get("session"),
        tokens_in=report.get("usage", {}).get("tokens_in", 0),
        tokens_out=report.get("usage", {}).get("tokens_out", 0),
        tokens_reasoning=report.get("usage", {}).get("tokens_reasoning", 0),
        cache_read=report.get("usage", {}).get("cache_read", 0),
        error=report.get("error"),
    )

    status = report["status"]
    if report["role"] in ("worker", "utility"):
        unit["attempts"] = int(unit.get("attempts", 0)) + 1
        unit["ended_at"] = now()
        unit["note"] = report.get("notes", "") or unit.get("note", "")
        if status == "DONE":
            unit["worker_sha"] = report.get("sha")
            unit["state"] = "review_ready"
        elif status == "BLOCKED":
            unit["state"] = "blocked"
        elif status == "NO-OP":
            unit["state"] = "noop"
    elif report["role"] == "explore":
        unit["attempts"] = int(unit.get("attempts", 0)) + 1
        unit["ended_at"] = now()
        unit["note"] = report.get("notes", "") or unit.get("note", "")
        if status == "DONE":
            unit["worker_sha"] = report.get("sha")
            unit["state"] = "review_ready" if report.get("files") else "noop"
        elif status == "BLOCKED":
            unit["state"] = "blocked"
        else:
            unit["state"] = "noop"
    elif report["role"] in VERDICT_ROLES:
        verdict = {
            "at": now(),
            "role": report["role"],
            "verdict": status,
            "family": report.get("family"),
            "sha": report.get("sha"),
            "model": model,
            "notes": report.get("notes", ""),
        }
        unit.setdefault("verdicts", []).append(verdict)
        if report["role"] == "reviewer":
            if status == "PASS":
                needed = required_reviews(unit)
                if len(approved_review_families(unit)) >= needed and unit.get("worker_sha"):
                    unit["reviewed_sha"] = unit["worker_sha"]
                    if critic_mode(manifest) == "required" and not approved_critic_families(unit):
                        unit["state"] = "critiquing"
                    else:
                        unit["state"] = "passed"
                else:
                    unit["state"] = "reviewing"
            elif status == "FAIL":
                unit["state"] = "changes_requested"
            else:
                note = f"reviewer blocked: {report.get('notes', '')}".strip()
                unit["note"] = (unit.get("note", "") + " | " + note).strip(" |")
        else:
            if status == "PASS":
                if len(approved_review_families(unit)) >= required_reviews(unit) and unit.get("worker_sha"):
                    unit["reviewed_sha"] = unit["reviewed_sha"] or unit["worker_sha"]
                    if critic_mode(manifest) in ("required", "advisory") and not approved_critic_families(unit):
                        unit["state"] = "critiquing"
                    else:
                        unit["state"] = "passed"
                else:
                    unit["state"] = "reviewing"
            elif status == "FAIL":
                if critic_mode(manifest) == "required":
                    unit["state"] = "changes_requested"
                else:
                    for finding in report.get("findings", []):
                        if not isinstance(finding, dict):
                            continue
                        if finding.get("severity") in ("blocker", "major"):
                            unit.setdefault("follow_ups", []).append(
                                f"critic advisory: {finding.get('message', '')}"
                            )
                    if len(approved_review_families(unit)) >= required_reviews(unit) and unit.get("worker_sha"):
                        unit["reviewed_sha"] = unit["reviewed_sha"] or unit["worker_sha"]
                        unit["state"] = "passed"
            else:
                note = f"critic blocked: {report.get('notes', '')}".strip()
                unit["note"] = (unit.get("note", "") + " | " + note).strip(" |")

    append_event(
        slug,
        {
            "type": "report",
            "unit": unit_id,
            "role": report["role"],
            "status": status,
            "path": str(path),
        },
    )
    save(slug, manifest)
    return {"path": str(path), "state": unit["state"]}


def latest_reports(slug: str, unit: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for relative in unit.get("reports", []):
        path = task_dir(slug) / relative
        if not path.exists():
            continue
        report = json.loads(path.read_text())
        result[report.get("role", "")] = report
    return result


# ------------------------------------------------------------------------ status


def usage_summary(manifest: dict) -> dict:
    """Aggregate real token and cost usage from recorded calls."""
    units: dict[str, dict[str, dict]] = {}
    models: dict[str, dict] = {}
    totals = {
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_reasoning": 0,
        "cache_read": 0,
        "cost_usd": 0.0,
    }
    for call in manifest.get("calls", []):
        tokens_in = int(call.get("tokens_in") or 0)
        tokens_out = int(call.get("tokens_out") or 0)
        reasoning = int(call.get("tokens_reasoning") or 0)
        cache_read = int(call.get("cache_read") or 0)
        cost = float(call.get("cost_usd") or 0.0)
        totals["calls"] += 1
        totals["tokens_in"] += tokens_in
        totals["tokens_out"] += tokens_out
        totals["tokens_reasoning"] += reasoning
        totals["cache_read"] += cache_read
        totals["cost_usd"] += cost
        unit = call.get("unit") or "(task)"
        role = call.get("role") or "unknown"
        row = units.setdefault(unit, {}).setdefault(
            role,
            {
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_reasoning": 0,
                "cache_read": 0,
                "cost_usd": 0.0,
            },
        )
        row["calls"] += 1
        row["tokens_in"] += tokens_in
        row["tokens_out"] += tokens_out
        row["tokens_reasoning"] += reasoning
        row["cache_read"] += cache_read
        row["cost_usd"] += cost
        model = call.get("model") or "unknown"
        model_row = models.setdefault(
            model,
            {
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_reasoning": 0,
                "cache_read": 0,
                "cost_usd": 0.0,
            },
        )
        model_row["calls"] += 1
        model_row["tokens_in"] += tokens_in
        model_row["tokens_out"] += tokens_out
        model_row["tokens_reasoning"] += reasoning
        model_row["cache_read"] += cache_read
        model_row["cost_usd"] += cost
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    for roles in units.values():
        for entry in roles.values():
            entry["cost_usd"] = round(entry["cost_usd"], 6)
    for row in models.values():
        row["cost_usd"] = round(row["cost_usd"], 6)
    return {
        "task": manifest.get("task"),
        "totals": totals,
        "units": [
            {"unit": unit, "roles": roles}
            for unit, roles in sorted(
                units.items(), key=lambda item: -sum(row["tokens_in"] for row in item[1].values())
            )
        ],
        "models": sorted(
            ({"model": model, **row} for model, row in models.items()),
            key=lambda row: -row["tokens_in"],
        ),
    }


def format_usage(data: dict) -> str:
    totals = data["totals"]
    lines = [
        f"Task: {data.get('task')}  calls: {totals['calls']}  "
        f"tokens in/out: {totals['tokens_in']}/{totals['tokens_out']}  "
        f"reasoning: {totals['tokens_reasoning']}  cache read: {totals['cache_read']}  "
        f"cost: {totals['cost_usd']:.4f}"
    ]
    for unit in data.get("units", []):
        for role, row in sorted(unit["roles"].items()):
            lines.append(
                f"{unit['unit']:<10} {role:<9} calls={row['calls']:<4} "
                f"in={row['tokens_in']:<9} out={row['tokens_out']:<8} "
                f"reason={row['tokens_reasoning']:<8} cache={row['cache_read']:<10} "
                f"cost={row['cost_usd']:.4f}"
            )
    return "\n".join(lines)


def status(manifest: dict, at: datetime | None = None, rate_window_min: int = 30) -> dict:
    at = at or datetime.now(timezone.utc)
    rows = []
    attention = []
    critic_mode_name = critic_mode(manifest)
    for uid, unit in manifest.get("units", {}).items():
        elapsed = (
            minutes_since(unit.get("started_at"), at)
            if unit.get("state") in ACTIVE_STATES
            else None
        )
        bound = EFFORT_MINUTES.get(unit.get("effort", "medium"), 30)
        overdue = elapsed is not None and elapsed > bound
        stalled = elapsed is not None and elapsed > bound * 1.5
        row = {
            "id": uid,
            "state": unit.get("state"),
            "effort": unit.get("effort"),
            "risk": unit.get("risk"),
            "model": unit.get("model"),
            "attempts": unit.get("attempts", 0),
            "elapsed_min": round(elapsed, 1) if elapsed is not None else None,
            "bound_min": bound,
            "overdue": overdue,
            "stalled": stalled,
            "reviews": f"{len(approved_review_families(unit))}/{required_reviews(unit)}",
            "critic": (
                f"{len(approved_critic_families(unit))}/1"
                if critic_mode_name == "required"
                else critic_mode_name
            ),
            "note": unit.get("note", ""),
        }
        rows.append(row)
        if stalled:
            attention.append(f"{uid}: stalled ({elapsed:.0f}m > {bound * 1.5:.0f}m)")
        elif overdue:
            attention.append(f"{uid}: overdue ({elapsed:.0f}m > {bound}m)")

    cutoff = at - timedelta(minutes=rate_window_min)
    rates: dict[str, dict] = {}
    for call in manifest.get("calls", []):
        error = call.get("error")
        if not error or not RATE_RE.search(str(error)):
            continue
        called_at = parse_time(call.get("at"))
        if called_at and called_at < cutoff:
            continue
        key = call.get("model") or "unknown"
        entry = rates.setdefault(key, {"model": key, "count": 0, "last": call.get("at")})
        entry["count"] += 1
        entry["last"] = call.get("at")
    for entry in rates.values():
        attention.append(f"{entry['model']}: {entry['count']} rate-limit errors")

    budget = manifest.get("budget", {})
    limit = budget.get("limit_usd")
    spent = float(budget.get("spent_usd", 0.0))
    pct = (spent / float(limit) * 100.0) if limit else None
    if limit and spent > float(limit):
        attention.append(f"budget exceeded: ${spent:.4f} > ${float(limit):.2f}")
    elif pct is not None and pct >= 80:
        attention.append(f"budget at {pct:.0f}%: ${spent:.4f} / ${float(limit):.2f}")

    return {
        "task": manifest.get("task"),
        "policy": manifest.get("policy", {}).get("name"),
        "target": manifest.get("target"),
        "units": rows,
        "rate_limits": list(rates.values()),
        "budget": {"limit_usd": limit, "spent_usd": spent, "percent": pct},
        "attention": attention,
        "active": sum(1 for row in rows if row["state"] in ACTIVE_STATES),
        "blocked": sum(1 for row in rows if row["state"] == "blocked"),
        "merged": sum(1 for row in rows if row["state"] == "merged"),
    }


def format_status(data: dict) -> str:
    lines = [
        f"Task: {data['task']}  policy: {data['policy']}  target: "
        f"{data['target'].get('repo')}@{data['target'].get('ref')}",
    ]
    budget = data["budget"]
    if budget["limit_usd"]:
        lines.append(
            f"Budget: ${budget['spent_usd']:.4f} / ${float(budget['limit_usd']):.2f} "
            f"({budget['percent']:.0f}%)"
        )
    else:
        lines.append(f"Budget: ${budget['spent_usd']:.4f} / no limit")
    lines.append("")
    lines.append(
        f"{'UNIT':<12} {'STATE':<16} {'EFFORT':<8} {'ELAPSED':<9} "
        f"{'REVIEWS':<8} {'CRITIC':<8} NOTE"
    )
    for row in data["units"]:
        elapsed = "-" if row["elapsed_min"] is None else f"{row['elapsed_min']:.0f}m"
        lines.append(
            f"{row['id']:<12} {row['state']:<16} {row['effort']:<8} {elapsed:<9} "
            f"{row['reviews']:<8} {str(row.get('critic', 'off')):<8} {row['note'][:40]}"
        )
    lines.append("")
    if data["attention"]:
        lines.append("ATTENTION")
        lines.extend(f"- {item}" for item in data["attention"])
    else:
        lines.append("No overdue units, rate limits or budget warnings.")
    return "\n".join(lines)


# ------------------------------------------------------------------------ render


def render_markdown(manifest: dict) -> str:
    target = manifest.get("target", {})
    budget = manifest.get("budget", {})
    lines = [
        f"# Orchestration report: {manifest.get('task')}",
        "",
        f"- Target: `{target.get('repo')}` @ `{target.get('ref')}` (start `{target.get('start_sha')}`, "
        f"final `{target.get('final_sha') or '-'}`)",
        f"- Model policy: `{manifest.get('policy', {}).get('name')}`",
        f"- Created: {manifest.get('created_at')}  Updated: {manifest.get('updated_at')}",
        f"- Spend: ${float(budget.get('spent_usd', 0.0)):.4f}"
        + (f" / ${float(budget['limit_usd']):.2f}" if budget.get("limit_usd") else " / no limit"),
        "",
        "## Units",
        "",
        "| Unit | State | Risk | Effort | Model | Reviews | Reviewed SHA | Merge SHA |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for uid, unit in manifest.get("units", {}).items():
        lines.append(
            f"| {uid} | {unit.get('state')} | {unit.get('risk')} | {unit.get('effort')} | "
            f"`{unit.get('model') or '-'}` | {len(approved_review_families(unit))}/"
            f"{required_reviews(unit)} | `{unit.get('reviewed_sha') or '-'}` | "
            f"`{unit.get('merge_sha') or '-'}` |"
        )
    lines.append("")
    calls = manifest.get("calls", [])
    if calls:
        by_role: dict[str, float] = {}
        for call in calls:
            by_role[call.get("role", "?")] = round(
                by_role.get(call.get("role", "?"), 0.0) + float(call.get("cost_usd", 0.0)), 6
            )
        lines.append("## Spend by role")
        lines.append("")
        for role, cost in sorted(by_role.items()):
            lines.append(f"- {role}: ${cost:.4f}")
        lines.append("")
    blockers = [
        (uid, unit)
        for uid, unit in manifest.get("units", {}).items()
        if unit.get("state") == "blocked"
    ]
    if blockers:
        lines.append("## Blockers")
        lines.append("")
        for uid, unit in blockers:
            lines.append(f"- **{uid}**: {unit.get('note') or 'no reason recorded'}")
        lines.append("")
    follow_ups = [
        (uid, item)
        for uid, unit in manifest.get("units", {}).items()
        for item in unit.get("follow_ups", [])
    ]
    if follow_ups:
        lines.append("## Follow-ups")
        lines.append("")
        for uid, item in follow_ups:
            lines.append(f"- **{uid}**: {item}")
        lines.append("")
    if manifest.get("approvals"):
        lines.append("## Approvals")
        lines.append("")
        for approval in manifest["approvals"]:
            lines.append(
                f"- {approval.get('at')}: {approval.get('scope')} "
                f"{('- ' + approval['note']) if approval.get('note') else ''}"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def owner_check(manifest: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    units = manifest.get("units", {})
    if not units:
        errors.append("no units recorded")
    for uid, unit in units.items():
        state = unit.get("state")
        if state == "passed":
            errors.append(f"{uid}: passed but not merged")
        elif state not in TERMINAL_STATES:
            errors.append(f"{uid}: not terminal ({state})")
        if state == "merged":
            if not unit.get("reviewed_sha"):
                errors.append(f"{uid}: merged without reviewed_sha")
            if len(approved_review_families(unit)) < required_reviews(unit):
                errors.append(f"{uid}: merged without the required independent PASS reviews")
            if critic_mode(manifest) == "required" and not approved_critic_families(unit):
                errors.append(f"{uid}: merged without the required independent critic PASS")
        if state == "blocked" and not unit.get("note"):
            errors.append(f"{uid}: blocked without a reason")
    if not manifest.get("calls"):
        warnings.append("no calls recorded; spend is unverifiable")
    limit = manifest.get("budget", {}).get("limit_usd")
    spent = float(manifest.get("budget", {}).get("spent_usd", 0.0))
    if limit is not None and spent > float(limit):
        errors.append(f"budget exceeded: ${spent:.4f} > ${float(limit):.2f}")
    return errors, warnings
