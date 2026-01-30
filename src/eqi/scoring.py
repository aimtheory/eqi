from __future__ import annotations

import math
import time
from typing import Any


# Deterministic, transparent scoring for "urgency" of filings for a day-trader workflow.
# This is not a prediction model; it's a triage heuristic so clients can sort/prioritize.
#
# Score ranges 0..100 (higher = more urgent).


def _norm_form(form_type: str | None) -> str:
    return (form_type or "").strip().upper().replace(" ", "")


def _form_weight(form_type: str | None) -> float:
    """Return a base weight in [0, 1] for filing relevance to dilution/raising-capital workflows."""
    ft = _norm_form(form_type)
    if not ft:
        return 0.0

    # High dilution / financing relevance
    if ft.startswith("S-1"):
        return 1.0
    if ft.startswith("S-3"):
        return 0.9
    if ft.startswith("424B"):
        return 0.85
    if ft.startswith("8-K"):
        return 0.7

    # Medium relevance (context, but less "instant dilution" specific)
    if ft.startswith("10-Q") or ft.startswith("10-K"):
        return 0.35

    # Lower dilution relevance / common-but-noisy forms
    if ft.startswith("S-8"):
        return 0.25
    if ft in ("DEF14A", "DEFA14A", "PRE14A", "PREM14A"):
        return 0.2

    return 0.3


def _age_seconds(discovered_at: Any, *, now_epoch: int) -> int:
    try:
        if discovered_at is None:
            return 0
        return max(0, int(now_epoch) - int(float(discovered_at)))
    except Exception:
        return 0


def score_filing_event(event: dict[str, Any], *, now_epoch: int | None = None) -> dict[str, Any]:
    """Attach score + score_components to a filing event dict (mutates and returns it)."""
    now_epoch = int(time.time()) if now_epoch is None else int(now_epoch)

    form_w = _form_weight(event.get("form_type"))

    # Recency decays quickly for a "react now" workflow.
    # Half-life ~ 2 hours: after 2h, recency contribution halves.
    age_s = _age_seconds(event.get("discovered_at"), now_epoch=now_epoch)
    half_life_s = 2 * 60 * 60
    tau = half_life_s / math.log(2)
    recency = math.exp(-age_s / tau) if tau > 0 else 1.0

    # Headroom factor: if authorized shares >> outstanding, potential issuance capacity is higher.
    # Keep effect small; many tickers won't have shares enriched yet.
    so = event.get("shares_outstanding")
    sa = event.get("shares_authorized")
    headroom_ratio = None
    headroom_factor = 0.0
    try:
        if isinstance(so, (int, float)) and isinstance(sa, (int, float)) and so and so > 0:
            headroom_ratio = float(sa) / float(so)
            # Normalize: ratio 1.0 -> 0, ratio 3.0 -> ~1.0, cap beyond that.
            headroom_factor = max(0.0, min(1.0, (headroom_ratio - 1.0) / 2.0))
    except Exception:
        headroom_ratio = None
        headroom_factor = 0.0

    # Confidence: when we have enriched share tags, we trust the headroom component more.
    has_shares = isinstance(so, (int, float)) and isinstance(sa, (int, float))
    confidence = 1.0 if has_shares else 0.85

    # Components (0..100) with deterministic weights.
    form_component = 60.0 * form_w
    recency_component = 30.0 * recency
    headroom_component = 10.0 * headroom_factor

    score = confidence * (form_component + recency_component + headroom_component)
    score = float(max(0.0, min(100.0, score)))

    event["score"] = score
    event["score_components"] = {
        "form": form_component,
        "recency": recency_component,
        "headroom": headroom_component,
        "confidence": confidence,
        "age_seconds": age_s,
        "headroom_ratio": headroom_ratio,
    }
    return event


def score_hotlist_item(item: dict[str, Any], *, now_epoch: int | None = None) -> dict[str, Any]:
    """Attach score + score_components to a hotlist item dict (mutates and returns it)."""
    now_epoch = int(time.time()) if now_epoch is None else int(now_epoch)

    # Reuse filing-style scoring as the "latest event" baseline.
    latest_like: dict[str, Any] = {
        "form_type": item.get("last_form_type") or item.get("form_type"),
        "discovered_at": item.get("last_discovered_at") or item.get("discovered_at"),
        "shares_outstanding": item.get("shares_outstanding"),
        "shares_authorized": item.get("shares_authorized"),
    }
    score_filing_event(latest_like, now_epoch=now_epoch)
    base_score = float(latest_like.get("score") or 0.0)
    base_components = dict(latest_like.get("score_components") or {})

    # Burst/activity: more filings in the window -> higher urgency to look.
    # Use log scaling so this doesn't dominate.
    event_count = item.get("event_count")
    burst = 0.0
    try:
        if isinstance(event_count, (int, float)):
            burst = 10.0 * math.log1p(float(event_count))
    except Exception:
        burst = 0.0

    score = float(max(0.0, min(100.0, base_score + burst)))
    item["score"] = score
    item["score_components"] = {
        "latest_event": base_score,
        "burst": burst,
        "event_count": event_count,
        "latest": base_components,
    }
    return item

