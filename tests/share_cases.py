from datetime import date
from decimal import Decimal as D
from eqi.share_facts import Fact, COVER, FORWARD, REVERSE, RATIO2, FLOAT

def fact(concept=COVER, value="100", end="2023-01-01", filed="2023-01-02",
         accession="synthetic-a", start=None, cik="0000000001"):
    unit = "USD" if concept == FLOAT else "pure" if concept in (FORWARD, REVERSE, RATIO2) else "shares"
    return Fact(cik, concept, unit, D(str(value)), date.fromisoformat(end),
                date.fromisoformat(start) if start else None, date.fromisoformat(filed),
                int(end[:4]), "FY", accession, "10-K")

def pair(c, tag=None, reverse=False):
    rows = [fact(), fact(value=D(str(c))*100, end="2024-01-01",
                        filed="2024-01-03", accession="synthetic-b")]
    if tag is not None:
        rows.append(fact(REVERSE if reverse else FORWARD, tag, "2023-07-01",
                         "2024-01-02", "synthetic-split"))
    return rows
