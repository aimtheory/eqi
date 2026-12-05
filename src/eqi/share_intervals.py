from dataclasses import dataclass
from decimal import Decimal as D
from eqi.share_events import Events

RECIPROCALS = tuple(D(1)/D(n) for n in
    (2,3,4,5,6,7,8,10,12,15,20,25,30,40,50,60,75,80,100,150,200,250,300,400,500,1000))
CONVENTIONAL = tuple(D(n) for n in (2,3,4,5,6,7,8,10,20,50,100)) + (
    D(3)/2, D(5)/2) + RECIPROCALS

@dataclass(frozen=True)
class Outcome:
    ratio: D | None
    multiplier: D
    source: str | None
    flags: tuple[str, ...]
    reverse: bool = False

def within(value, other, percent):
    width = D(percent)/100
    return other*(1-width) <= value <= other*(1+width)

def interval(c: D, e: Events, authorized_ratio: D | None) -> Outcome:
    flags = set()
    if e.present:
        residual = c/e.multiplier
        inverted = (not e.conflict and not e.reverse and c < D('.99')
                    and residual < D('.8') and c*e.multiplier >= D('.99'))
        # A reverse candidate, like a forward one, needs the count at four fifths of what the
        # tags explain; a set the count did not follow is withheld and never divides a window.
        usable = not e.conflict and (inverted or residual >= D('.8'))
        if usable:
            m = 1/e.multiplier if inverted else e.multiplier
            residual = c/m
            if inverted:
                flags.add('split_tag_inverted')
            if residual < D('.99') or residual > D('1.01'):
                flags.add('split_residual')
            if residual >= 4 or (inverted and residual > D('1.01')):
                flags.add('split_tag_unmatched')
            return Outcome(residual-1, m, 'xbrl_tag', tuple(sorted(flags)), e.reverse)
        if e.conflict:
            flags.add('split_conflict')
        flags.add('split_tag_withheld')
    elif authorized_ratio is not None:
        match = next((m for m in RECIPROCALS if within(c,m,1)
                      and within(authorized_ratio,c,5)), None)
        if match is not None:
            return Outcome(c/match-1, match, 'authorized_ratio', ())
        if any(within(authorized_ratio,m,5) for m in RECIPROCALS):
            flags.add('split_authorized_mismatch')
    if flags:
        if c >= D('1.25'):
            flags.add('large_increase')
            return Outcome(c-1, D(1), None, tuple(sorted(flags)), e.reverse)
        return Outcome(None, D(1), None, tuple(sorted(flags)), e.reverse)
    if c >= D('1.25'):
        flags.add('large_increase')
        if any(within(c,m,1) for m in CONVENTIONAL):
            flags.add('possible_split_unconfirmed')
        return Outcome(c-1, D(1), None, tuple(sorted(flags)))
    if c <= D('.8'):
        return Outcome(None, D(1), None, ('unexplained_decrease',))
    return Outcome(c-1, D(1), None, ('decrease_unexplained',) if c < 1 else ())
