from datetime import timedelta

def is_stale(series_facts, session):
    eligible = [f for f in series_facts if f.filed_date < session]
    if not eligible:
        return True
    latest = max(eligible,key=lambda f:(f.filed_date,f.accession,f.period_end))
    ends = sorted({f.period_end for f in eligible},reverse=True)
    age = 455 if len(ends) >= 2 and (ends[0]-ends[1]).days >= 300 else 200
    return latest.filed_date < session-timedelta(days=age)
