from datetime import date, timedelta
from decimal import Decimal as D
from eqi.share_facts import COVER, BALANCE, AUTH, UNLIMITED, FLOAT, fact_key
from eqi.share_events import events
from eqi.share_intervals import interval, within

BLOCK_FIELDS = ('baseline_accession','baseline_period_end','baseline_shares',
                'interval_days','split_factor','split_source','ratio','quality_flags')
LEVEL_FIELDS = ('cik','ticker','accession','form','source_tag','period_end','filed_date',
    'shares_outstanding','authorized_shares','authorized_as_of','headroom_shares',
    'public_float_value','public_float_as_of','ratio_effective','ratio_window','quality_flags')
OBS_FIELDS = LEVEL_FIELDS + tuple(f'{name}_{w}' for w in ('12m','prev') for name in BLOCK_FIELDS)

def latest(facts, concepts, known):
    eligible = [f for f in facts if f.concept in concepts and f.filed_date <= known]
    return max(eligible, key=lambda f:(f.filed_date,f.period_end,f.accession)) if eligible else None

def best(rows):
    return min(rows, key=lambda o:(-date.fromisoformat(o['period_end']).toordinal(),
        -date.fromisoformat(o['filed_date']).toordinal(), o['accession'])) if rows else None

def previous(rows, end, known):
    return best([o for o in rows if o['shares_outstanding'] is not None
        and date.fromisoformat(o['period_end']) < end
        and date.fromisoformat(o['filed_date']) <= known])

def auth_ratio(facts, earlier, later):
    a = latest(facts,(AUTH,UNLIMITED),date.fromisoformat(earlier['filed_date']))
    b = latest(facts,(AUTH,UNLIMITED),date.fromisoformat(later['filed_date']))
    return b.value/a.value if a and b and a.concept == b.concept == AUTH and a.value > 0 else None

def outcome(facts, earlier, later, known):
    e = events(facts,date.fromisoformat(earlier['period_end']),
               date.fromisoformat(later['period_end']),known)
    return interval(later['shares_outstanding']/earlier['shares_outstanding'],
                    e,auth_ratio(facts,earlier,later))

def block(facts, baseline, current, chain, known, missing_flag='no_baseline_in_window'):
    result = dict.fromkeys(BLOCK_FIELDS)
    result['quality_flags'] = []
    if baseline is None:
        result['quality_flags'] = [missing_flag]
        return result
    result.update(baseline_accession=baseline['accession'],
        baseline_period_end=baseline['period_end'], baseline_shares=baseline['shares_outstanding'],
        interval_days=(date.fromisoformat(current['period_end'])-
                       date.fromisoformat(baseline['period_end'])).days)
    if current['shares_outstanding'] is None:
        result['quality_flags'] = ['observation_unknown']
        return result
    outcomes = []
    later = current
    while later['period_end'] > baseline['period_end']:
        earlier = chain[(later['accession'],later['period_end'])]
        if earlier is None:
            raise ValueError('baseline is not on previous chain')
        outcomes.append(outcome(facts,earlier,later,known))
        later = earlier
    flags = {f for o in outcomes for f in o.flags if f != 'large_increase'}
    multiplier = D(1)
    for o in outcomes:
        multiplier *= o.multiplier
    sources = sorted({o.source for o in outcomes if o.source})
    # A3: a window whose intervals used different sources reads `mixed`.
    result.update(split_factor=multiplier,
                  split_source='mixed' if len(sources) > 1 else (sources[0] if sources else None))
    if 'suspect_scale' in baseline['quality_flags']:
        flags.add('baseline_suspect')
    if any(o.ratio is None for o in outcomes):
        flags.add('doubt_interval_carried')
        flags.update(f for o in outcomes if o.ratio is None for f in o.flags)
    if 'baseline_suspect' not in flags and 'doubt_interval_carried' not in flags:
        result['ratio'] = (current['shares_outstanding']/baseline['shares_outstanding'])/multiplier-1
        if result['ratio'] >= D('.25'):
            flags.add('large_increase')
    else:
        flags.update(f for o in outcomes for f in o.flags if f == 'large_increase')
    result['quality_flags'] = sorted(flags)
    return result


def level_value(f, facts, prev, conflicts):
    flags = set()
    if fact_key(f) in conflicts:
        return None, {'ambiguous_duplicate'}
    kept = f.value
    other = BALANCE if f.concept == COVER else COVER
    # A3: the other tag's fact of an accession is the one with the greatest period_end, ties by
    # accession. Two such facts with different values are ambiguous, whatever their order in the list.
    top = sorted((q for q in facts if q.concept == other and q.accession == f.accession
                  and q.filed_date <= f.filed_date and q.value > 0),
                 key=lambda q:(q.period_end,q.accession), reverse=True)
    if top and len({q.value for q in top if q.period_end == top[0].period_end}) > 1:
        return None, {'ambiguous_duplicate'}
    q = top[0] if top else None
    # A3 scale check. Both references come from the tag, never from c. The factor needs two
    # positive values: a count of zero or below has none, and is left to the plausibility test.
    if f.value > 0 and q is not None and any(
            within(max(q.value,f.value)/min(q.value,f.value),D(n),1) for n in (1000,1000000)):
        flags.add('suspect_scale')
        if prev is not None:
            e = events(facts,date.fromisoformat(prev['period_end']),f.period_end,f.filed_date)
            m = e.multiplier if e.present and not e.conflict else D(1)
            refs = (prev['shares_outstanding']*m,prev['shares_outstanding']/m)
            keep = {v for v in (f.value,q.value) if any(within(v,r,10) for r in refs)}
            if len(keep) != 1:
                return None, {'suspect_scale_unresolved'}
            kept = keep.pop()
        # With no previous observation the series tag's value is kept, flagged suspect_scale.
    # A1: the plausibility test runs after the scale check, on the value it keeps.
    if kept <= 1:
        return None, {'implausible_shares'}
    return kept, flags

def derive(facts, source_tag, tickers, conflicts=frozenset()):
    output = []
    # One observation per A1 key. Two series-tag facts of one accession and period_end with
    # different values are one unknown observation, whatever their period_start or unit (A1).
    # The row is the group's earliest filing, and only values filed on or before that date
    # collide: every input to an observation is selected as of its own filing date, so a value
    # first filed later is unknown there and nulls nothing. A conflict within one filing date
    # stays a null observation flagged ambiguous_duplicate.
    grouped = {}
    for f in sorted(facts,key=lambda x:(x.filed_date,x.accession,x.period_end,x.form)):
        if f.concept == source_tag:
            grouped.setdefault((f.cik,f.concept,f.accession,f.period_end),[]).append(f)
    rows = sorted(((fs[0], len({g.value for g in fs if g.filed_date <= fs[0].filed_date}) > 1)
                   for fs in grouped.values()),
                  key=lambda r:(r[0].filed_date,r[0].accession,r[0].period_end))
    for f, collides in rows:
        prev = previous(output,f.period_end,f.filed_date)
        value, flags = level_value(f,facts,prev,conflicts)
        if collides:
            value, flags = None, {'ambiguous_duplicate'}
        if source_tag == BALANCE:
            flags.add('balance_sheet_source')
        if not tickers.get(f.accession):
            flags.add('ticker_unresolved')
        row = dict.fromkeys(OBS_FIELDS)
        row.update(cik=f.cik,ticker=tickers.get(f.accession),accession=f.accession,
            form=f.form,source_tag=source_tag,period_end=f.period_end.isoformat(),
            filed_date=f.filed_date.isoformat(),shares_outstanding=value)
        auth = latest(facts,(AUTH,UNLIMITED),f.filed_date)
        if auth is None:
            flags.add('authorized_missing')
        elif auth.concept == UNLIMITED:
            flags.add('authorized_unlimited')
        else:
            row.update(authorized_shares=auth.value,authorized_as_of=auth.period_end.isoformat())
            if value is not None:
                scale = any(within(auth.value/value,D(n),1) for n in (1000,1000000))
                if scale:
                    flags.add('suspect_scale')
                else:
                    row['headroom_shares'] = auth.value-value
                if value > auth.value:
                    flags.add('exceeds_authorized')
        floating = latest(facts,(FLOAT,),f.filed_date)
        if floating:
            row.update(public_float_value=floating.value,public_float_as_of=floating.period_end.isoformat())
        row['quality_flags'] = sorted(flags)
        annual = best([o for o in output if o['shares_outstanding'] is not None
            and date.fromisoformat(o['filed_date']) <= f.filed_date
            and 345 <= (f.period_end-date.fromisoformat(o['period_end'])).days <= 455])
        # A3: every previous link is rebuilt as known on this row's filing date, never the link
        # an earlier row stored, so a later restatement is honoured for this row only.
        links = chain_for(output, row)
        for name,baseline,missing in (('prev',prev,'no_previous_observation'),
                                      ('12m',annual,'no_baseline_in_window')):
            b = block(facts,baseline,row,links,f.filed_date,missing)
            row.update({f'{key}_{name}':value for key,value in b.items()})
        selected = '12m' if row['ratio_12m'] is not None else 'prev' if row['ratio_prev'] is not None else None
        row['ratio_window'] = selected
        row['ratio_effective'] = row[f'ratio_{selected}'] if selected else None
        if selected == 'prev':
            row['quality_flags_prev'] = sorted(set(row['quality_flags_prev']) | {'short_window'})
        output.append(row)
    return output


def chain_for(output, row):
    """Map every node on the row's chain to its previous observation, as known on the row's filing date."""
    known = date.fromisoformat(row['filed_date'])
    chain, node = {}, row
    while node is not None:
        chain[(node['accession'], node['period_end'])] = previous(
            output, date.fromisoformat(node['period_end']), known)
        node = chain[(node['accession'], node['period_end'])]
    return chain

def chain_outcomes(facts, row, chain, known):
    """Every interval on the row's chain, newest first, as ((accession, period_end), Outcome).
    The key is the interval's later observation. S0.4 and S7 count distinct shapes from here."""
    if row['shares_outstanding'] is None:
        return []
    intervals, later = [], row
    while True:
        earlier = chain[(later['accession'], later['period_end'])]
        if earlier is None:
            return intervals
        intervals.append(((later['accession'], later['period_end']),
                         outcome(facts, earlier, later, known)))
        later = earlier

def withheld_reverse_intervals(facts, output, row, chain, known):
    """Keys of the row's intervals that hold a withheld reverse candidate."""
    return {key for key, o in chain_outcomes(facts, row, chain, known)
            if o.reverse and 'split_tag_withheld' in o.flags}
