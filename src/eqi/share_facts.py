from dataclasses import dataclass
from datetime import date
from decimal import Decimal

COVER = "dei:EntityCommonStockSharesOutstanding"
BALANCE = "us-gaap:CommonStockSharesOutstanding"
AUTH = "us-gaap:CommonStockSharesAuthorized"
UNLIMITED = "us-gaap:CommonStockSharesAuthorizedUnlimited"
FLOAT = "dei:EntityPublicFloat"
FORWARD = "us-gaap:StockholdersEquityNoteStockSplitConversionRatio1"
REVERSE = "us-gaap:StockholdersEquityNoteStockSplitConversionRatio1Reverse"
RATIO2 = "us-gaap:StockholdersEquityNoteStockSplitConversionRatio2"
CONCEPTS = (COVER, BALANCE, AUTH, UNLIMITED, FLOAT, FORWARD, REVERSE)

class FactDecodeError(ValueError):
    pass

@dataclass(frozen=True)
class Fact:
    cik: str
    concept: str
    unit: str
    value: Decimal
    period_end: date
    period_start: date | None
    filed_date: date
    fiscal_year: int | None
    fiscal_period: str | None
    accession: str
    form: str

def fact_key(f: Fact) -> tuple[str, ...]:
    taxonomy, tag = f.concept.split(":", 1)
    return (f.cik, taxonomy, tag, f.unit, f.period_end.isoformat(),
            f.period_start.isoformat() if f.period_start else "",
            f.filed_date.isoformat(), f.accession, f.form)

def decode(cik: str, concept: str, payload: dict) -> tuple[Fact, ...]:
    taxonomy, tag = concept.split(":", 1)
    if (payload.get("taxonomy"), payload.get("tag"), str(payload.get("cik")).zfill(10)) != (
            taxonomy, tag, cik):
        raise FactDecodeError("companyconcept identity mismatch")
    unit = "USD" if concept == FLOAT else "pure" if concept in (FORWARD, REVERSE, RATIO2) else "shares"
    result = []
    try:
        for entry in payload["units"].get(unit, []):
            value = Decimal(str(entry["val"]))
            if not value.is_finite():
                raise FactDecodeError("nonfinite fact")
            result.append(Fact(cik, concept, unit, value,
                date.fromisoformat(entry["end"]),
                date.fromisoformat(entry["start"]) if entry.get("start") else None,
                date.fromisoformat(entry["filed"]), entry.get("fy"), entry.get("fp"),
                entry["accn"], entry["form"]))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise FactDecodeError("malformed companyconcept fact") from exc
    return tuple(result)
