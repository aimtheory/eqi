from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from eqi.share_facts import FORWARD, REVERSE

@dataclass(frozen=True)
class Events:
    multiplier: D
    reverse: bool
    conflict: bool
    present: bool

def events(facts, start: date, end: date, known_on: date) -> Events:
    selected = []
    for concept in (FORWARD, REVERSE):
        candidates = sorted((f for f in facts if f.concept == concept
            and f.filed_date <= known_on and f.value > 0 and f.value != 1),
            key=lambda f: (f.period_start or f.period_end, f.period_end,
                           f.filed_date, f.accession))
        components = []
        for f in candidates:
            low = f.period_start or f.period_end
            if components and low <= components[-1][1]:
                group, high = components[-1]
                group.append(f)
                components[-1] = (group, max(high, f.period_end))
            else:
                components.append(([f], f.period_end))
        for group, high in components:
            event_end = min(f.period_end for f in group)
            if start < event_end <= end:
                first = min(group, key=lambda f: (f.filed_date, f.accession, f.period_end))
                selected.append((concept, first.value, len({f.value for f in group}) != 1))
    conflict = any(item[2] for item in selected)
    multiplier = D(1)
    reverse = False
    for concept, value, _ in selected:
        multiplier *= value if concept == FORWARD else D(1)/value
        reverse |= concept == REVERSE or value < 1
    return Events(D(1) if conflict else multiplier, reverse, conflict, bool(selected))
