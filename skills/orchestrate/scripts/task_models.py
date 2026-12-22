#!/usr/bin/env python3
"""Model catalog parsing, selection, pricing and fallback helpers."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from task_base import (
    ACTIVE_STATES,
    FANOUT_WARN,
    RATE_COOLDOWN_MIN,
    RATE_RE,
    SKILL_DIR,
    parse_time,
)

_MODEL_CACHE: tuple[dict[str, int], dict[str, tuple[float, float]]] | None = None
_FREE_TWIN_CACHE: dict[str, str | None] | None = None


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


ROLE_VARIANT_PREFERENCE = {
    "worker": ("high", "medium", "low"),
    "reviewer": ("high", "medium", "low"),
    "critic": ("high", "xhigh", "max", "medium", "low"),
    "explore": ("low", "minimal", "medium"),
    "utility": ("low", "minimal", "medium"),
}


def preferred_variant(variants: list[str], role: str | None) -> str:
    if not variants:
        return "none"
    for candidate in ROLE_VARIANT_PREFERENCE.get(role or "reviewer", ()):
        if candidate in variants:
            return candidate
    if "low" in variants:
        return "low"
    return variants[0]


def reviewer_candidates(
    implementer_family: str | None,
    policy: str,
    exclude_families: list[str] | None = None,
    *,
    role: str = "reviewer",
) -> list[dict]:
    """Independent verdict/action models in policy order.

    default: tier 0 then tier 1. tier2-only: tier 2 only. Never tier 3.
    Variants are selected by role: high for workers/reviewers/critics, low for
    explore/utility, with the first listed variant as fallback.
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
        variant = preferred_variant(variants, role)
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
