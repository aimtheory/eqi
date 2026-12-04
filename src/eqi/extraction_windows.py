from __future__ import annotations

from functools import lru_cache
import re


HEAD_CHARS = 3_000
WINDOW_RADIUS = 500
MAX_HITS_PER_ANCHOR = 2
WINDOW_MARKER = "\n[…]\n"

OFFERING_ANCHORS: tuple[str, ...] = (
    "gross proceeds",
    "net proceeds",
    "offering price",
    "per share",
    "shares of common stock",
    "public offering",
    "warrant",
    "exercise price",
    "conversion price",
    "principal amount",
    "expire",
)
PROCEEDS_ANCHORS: tuple[str, ...] = (
    "gross proceeds",
    "net proceeds",
    "aggregate offering price",
    "aggregate principal amount",
)


@lru_cache(maxsize=16)
def _anchor_pattern(anchors: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join(re.escape(anchor) for anchor in anchors), re.IGNORECASE)


def has_extraction_anchor(text: str, anchors: tuple[str, ...] = OFFERING_ANCHORS) -> bool:
    """Whether the text mentions any of the offering terms."""
    return _anchor_pattern(anchors).search(text or "") is not None


def select_extraction_windows(text: str, *, max_chars: int, anchors: tuple[str, ...] = OFFERING_ANCHORS) -> str:
    """Narrow a filing to its cover page plus neighborhoods that mention offering terms.

    Text that already fits is returned unchanged. Otherwise whole windows are
    selected in document order, at most two hits per term, never more than
    ``max_chars`` source characters in total.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    text = text or ""
    if len(text) <= max_chars:
        return text

    head_end = min(HEAD_CHARS, max_chars)
    spans: list[tuple[int, int]] = [(0, head_end)]
    used = head_end
    hits: dict[str, int] = {}
    for match in _anchor_pattern(anchors).finditer(text):
        term = match.group(0).lower()
        if hits.get(term, 0) >= MAX_HITS_PER_ANCHOR:
            continue
        hits[term] = hits.get(term, 0) + 1
        start = max(0, match.start() - WINDOW_RADIUS)
        end = min(len(text), match.end() + WINDOW_RADIUS)
        if any(start < e and s < end for s, e in spans):
            continue
        if used + (end - start) > max_chars:
            continue
        spans.append((start, end))
        used += end - start
    spans.sort()
    return WINDOW_MARKER.join(text[s:e] for s, e in spans)
