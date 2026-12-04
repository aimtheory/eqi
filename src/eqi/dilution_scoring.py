from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any

from eqi.dilution_schema import DilutionSchema
from eqi.price_feed import PriceFeed, calculate_warrant_moneyness


_RATING_UNKNOWN = "Unknown"
_RATING_LOW = "Low"
_RATING_MEDIUM = "Medium"
_RATING_HIGH = "High"


@dataclass(frozen=True)
class ScoreResult:
    score: float
    rating: str


class DilutionScoringEngine:
    _DEFAULT_SCORE_VERSIONS: dict[str, dict[str, Any]] = {
        "v1.0": {
            "weights": {
                "offering_ability": 0.25,
                "dilution_pct": 0.25,
                "offering_frequency": 0.20,
                "cash_need": 0.15,
                "warrant_exercise": 0.15,
            }
        },
        "v2.0": {
            "weights": {
                "offering_ability": 0.80,
                "dilution_pct": 0.05,
                "offering_frequency": 0.05,
                "cash_need": 0.05,
                "warrant_exercise": 0.05,
            }
        }
    }

    def __init__(self, schema: DilutionSchema, price_feed: PriceFeed | None = None) -> None:
        self._schema = schema
        self._price_feed = price_feed

    @staticmethod
    def _normalize_cik(cik: str | None) -> str:
        return (cik or "").strip()

    @staticmethod
    def _normalize_ticker(ticker: str | None) -> str | None:
        text = (ticker or "").strip().upper()
        return text or None

    @staticmethod
    def _json_dumps(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    @classmethod
    def get_score_version(cls, version_id: str | None) -> dict[str, Any]:
        version = (version_id or "v1.0").strip() or "v1.0"
        payload = cls._DEFAULT_SCORE_VERSIONS.get(version, cls._DEFAULT_SCORE_VERSIONS["v1.0"])
        return {"version_id": version, "weights": dict(payload["weights"])}

    @staticmethod
    def _rating_from_score(score: float | None) -> str:
        if score is None or score <= 0:
            return _RATING_UNKNOWN
        if score >= 70:
            return _RATING_HIGH
        if score >= 40:
            return _RATING_MEDIUM
        return _RATING_LOW

    @staticmethod
    def _sub_rating(score: float | None) -> str:
        if score is None or score <= 0:
            return _RATING_UNKNOWN
        if score >= 70:
            return _RATING_HIGH
        if score >= 40:
            return _RATING_MEDIUM
        return _RATING_LOW

    @staticmethod
    def _rating_for_dilution_pct(score: float | None) -> str:
        if score is None or score <= 0:
            return _RATING_UNKNOWN
        if score > 50:
            return _RATING_HIGH
        if score > 20:
            return _RATING_MEDIUM
        return _RATING_LOW

    @staticmethod
    def _rating_for_offering_frequency(count_12m: int, count_24m: int) -> str:
        if count_12m >= 3 or count_24m >= 5:
            return _RATING_HIGH
        if count_12m >= 2 or count_24m >= 3:
            return _RATING_MEDIUM
        if count_12m >= 1:
            return _RATING_LOW
        return _RATING_UNKNOWN

    @staticmethod
    def _rating_for_cash_need(months_remaining: float | None) -> str:
        if months_remaining is None:
            return _RATING_UNKNOWN
        if months_remaining < 6:
            return _RATING_HIGH
        if months_remaining < 12:
            return _RATING_MEDIUM
        if months_remaining < 24:
            return _RATING_LOW
        return _RATING_UNKNOWN

    @staticmethod
    def _rating_for_warrant_risk(*, near_expiration_count: int | None = None, itm_ratio: float | None = None) -> str:
        if itm_ratio is not None:
            if itm_ratio > 25:
                return _RATING_HIGH
            if itm_ratio > 0:
                return _RATING_MEDIUM
            return _RATING_LOW
        if near_expiration_count is None:
            return _RATING_UNKNOWN
        return _RATING_MEDIUM if near_expiration_count > 0 else _RATING_LOW

    @staticmethod
    def _maybe_float(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_iso8601(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            return text or None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        return str(value)

    @staticmethod
    def _filed_epoch(row: dict[str, Any]) -> float | None:
        text = str(row.get("filed_date") or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text[:10]).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    def _latest_rows(self, cik: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        issuer = self._schema.get_latest_issuer_state(cik)
        offerings = self._schema.list_offerings(cik)
        registrations = self._schema.list_registrations(cik)
        warrants = self._schema.list_warrants(cik)
        return issuer, offerings, registrations, warrants

    @staticmethod
    def _window_seconds(months: int) -> int:
        return int(months * 30 * 24 * 60 * 60)

    def score_offering_ability(self, cik: str) -> dict[str, Any]:
        issuer, offerings, registrations, _warrants = self._latest_rows(cik)
        score = 0.0
        reasons: list[str] = []

        active_shelves = sum(
            1
            for row in registrations
            if (row.get("status") or "").upper() not in {"EXPIRED", "FULLY_DRAWN"}
            and (
                self._maybe_float(row.get("shares_remaining")) is not None
                or self._maybe_float(row.get("dollar_remaining")) is not None
            )
        )
        active_atms = sum(1 for row in offerings if (row.get("status") or "").upper() not in {"COMPLETED", "WITHDRAWN"} and (row.get("form_type") or "").upper().startswith("424B"))
        pending_s1 = sum(1 for row in offerings if (row.get("status") or "").upper() not in {"COMPLETED", "WITHDRAWN"} and (row.get("form_type") or "").upper().startswith("S-1"))

        if active_shelves > 0:
            score += 40.0
            reasons.append("active_shelves")
        if active_atms > 0:
            score += 30.0
            reasons.append("active_atms")
        if pending_s1 > 0:
            score += 30.0
            reasons.append("pending_s1")

        shelf_capacity_remaining = 0.0
        shelf_capacity_remaining_dollars = 0.0
        for row in registrations:
            remaining = self._maybe_float(row.get("shares_remaining"))
            if remaining is not None:
                shelf_capacity_remaining += max(0.0, remaining)
            remaining_dollars = self._maybe_float(row.get("dollar_remaining"))
            if remaining_dollars is not None:
                shelf_capacity_remaining_dollars += max(0.0, remaining_dollars)
        if shelf_capacity_remaining > 10_000_000:
            score += 20.0
            reasons.append("shelf_capacity_remaining_gt_10m")

        score = float(min(100.0, score))
        return {
            "score": score,
            "rating": self._sub_rating(score),
            "details": {
                "active_shelves": active_shelves,
                "active_atms": active_atms,
                "pending_s1": pending_s1,
                "shelf_capacity_remaining": shelf_capacity_remaining,
                "shelf_capacity_remaining_dollars": shelf_capacity_remaining_dollars,
                "reasons": reasons,
            },
        }

    def score_dilution_pct(self, cik: str) -> dict[str, Any]:
        issuer = self._schema.get_latest_issuer_state(cik)
        if not issuer:
            return {"score": None, "rating": _RATING_UNKNOWN, "details": {"reason": "missing_issuer_state"}}

        shares_outstanding = self._maybe_float(issuer.get("shares_outstanding"))
        if not shares_outstanding or shares_outstanding <= 0:
            return {"score": None, "rating": _RATING_UNKNOWN, "details": {"reason": "missing_shares_outstanding"}}

        cutoff_epoch = int(datetime.now(tz=timezone.utc).timestamp()) - self._window_seconds(24)
        total_issued = 0.0
        for row in self._schema.list_offerings(cik):
            filed_epoch = self._filed_epoch(row)
            if filed_epoch is None or filed_epoch < cutoff_epoch:
                continue
            shares_offered = self._maybe_float(row.get("shares_offered"))
            if shares_offered is not None and shares_offered > 0:
                total_issued += shares_offered

        pct = (total_issued / shares_outstanding) * 100.0
        pct = float(max(0.0, min(100.0, pct)))
        return {
            "score": pct,
            "rating": self._rating_for_dilution_pct(pct),
            "details": {"shares_issued": total_issued, "shares_outstanding": shares_outstanding, "dilution_pct": pct},
        }

    def score_offering_frequency(self, cik: str) -> dict[str, Any]:
        now = int(datetime.now(tz=timezone.utc).timestamp())
        offerings = self._schema.list_offerings(cik)
        count_12m = 0
        count_24m = 0
        for row in offerings:
            filed_epoch = self._filed_epoch(row)
            if filed_epoch is None:
                continue
            age = now - filed_epoch
            if age <= self._window_seconds(24):
                count_24m += 1
            if age <= self._window_seconds(12):
                count_12m += 1

        if count_12m >= 3 or count_24m >= 5:
            score = 100.0
        elif count_12m >= 2 or count_24m >= 3:
            score = 70.0
        elif count_12m >= 1:
            score = 40.0
        else:
            score = 0.0
        return {
            "score": score if score > 0 else None,
            "rating": self._rating_for_offering_frequency(count_12m, count_24m),
            "details": {"count_12m": count_12m, "count_24m": count_24m},
        }

    def score_cash_need(self, cik: str) -> dict[str, Any]:
        issuer = self._schema.get_latest_issuer_state(cik)
        if not issuer:
            return {"score": None, "rating": _RATING_UNKNOWN, "details": {"reason": "missing_issuer_state"}}

        cash_on_hand = self._maybe_float(issuer.get("cash_on_hand"))
        burn_rate = self._maybe_float(issuer.get("burn_rate"))
        if cash_on_hand is None or burn_rate is None or cash_on_hand < 0 or burn_rate < 0:
            return {"score": None, "rating": _RATING_UNKNOWN, "details": {"reason": "missing_cash_or_burn"}}

        if burn_rate == 0:
            return {
                "score": 0.0,
                "rating": _RATING_LOW,
                "details": {"cash_on_hand": cash_on_hand, "burn_rate": burn_rate, "months_remaining": None, "reason": "no_burn"},
            }

        months_remaining = cash_on_hand / burn_rate
        if months_remaining < 6:
            score = 100.0
        elif months_remaining < 12:
            score = 70.0
        elif months_remaining < 24:
            score = 40.0
        else:
            score = 0.0
        return {
            "score": score if score > 0 else None,
            "rating": self._rating_for_cash_need(months_remaining),
            "details": {"cash_on_hand": cash_on_hand, "burn_rate": burn_rate, "months_remaining": months_remaining},
        }

    def score_warrant_exercise_risk(self, cik: str, *, ticker: str | None = None, price: float | None = None, price_date: str | None = None) -> dict[str, Any]:
        warrants = self._schema.list_warrants(cik)
        if not warrants:
            return {"score": 0.0, "rating": _RATING_LOW, "details": {"near_expiration_count": 0, "itm_ratio": None, "price_source": "none"}}

        price_source = "provided" if price is not None else "none"
        ticker_norm = self._normalize_ticker(ticker)
        if price is None and self._price_feed is not None and ticker_norm:
            price = self._price_feed.get_price(ticker_norm, price_date)
            if price is not None:
                price_source = "feed"

        if price is None:
            now = datetime.now(tz=timezone.utc).date()
            near_expiration = 0
            for row in warrants:
                expiration = self._to_iso8601(row.get("expiration_date"))
                if not expiration:
                    continue
                try:
                    exp_date = datetime.fromisoformat(expiration[:10]).date()
                except ValueError:
                    continue
                if (exp_date - now).days <= 90:
                    near_expiration += 1
            if near_expiration > 0:
                score = 70.0
                rating = _RATING_MEDIUM
            else:
                score = 40.0
                rating = _RATING_LOW
            return {"score": score, "rating": rating, "details": {"near_expiration_count": near_expiration, "itm_ratio": None, "price_source": price_source}}

        in_the_money = 0.0
        total = 0.0
        weighted_moneyness = 0.0
        for row in warrants:
            strike = self._maybe_float(row.get("exercise_price"))
            shares = self._maybe_float(row.get("shares_underlying"))
            if strike is None or shares is None or shares <= 0:
                continue
            total += shares
            moneyness = calculate_warrant_moneyness(float(price), strike)
            weighted_moneyness += moneyness * shares
            if float(price) > strike:
                in_the_money += shares
        itm_ratio = (in_the_money / total * 100.0) if total > 0 else 0.0
        avg_moneyness = (weighted_moneyness / total) if total > 0 else 0.0
        if itm_ratio > 25:
            score = 100.0
        elif itm_ratio > 0:
            score = 70.0
        else:
            score = 40.0
        return {
            "score": score,
            "rating": self._rating_for_warrant_risk(itm_ratio=itm_ratio),
            "details": {"itm_ratio": itm_ratio, "avg_moneyness": avg_moneyness, "market_price": float(price), "price_source": price_source, "warrants_total": total},
        }

    def build_candidate_dilution_rating(self, cik: str, ticker: str | None, score_version_id: str | None) -> dict[str, Any]:
        """Compute a candidate dilution rating without mutating score history."""

        cik_norm = self._normalize_cik(cik)
        ticker_norm = self._normalize_ticker(ticker)
        version = self.get_score_version(score_version_id)
        weights = version["weights"]

        offering_ability = self.score_offering_ability(cik_norm)
        dilution_pct = self.score_dilution_pct(cik_norm)
        offering_frequency = self.score_offering_frequency(cik_norm)
        cash_need = self.score_cash_need(cik_norm)
        warrant_exercise = self.score_warrant_exercise_risk(cik_norm, ticker=ticker_norm)

        sub_scores = {
            "offering_ability": offering_ability,
            "dilution_pct": dilution_pct,
            "offering_frequency": offering_frequency,
            "cash_need": cash_need,
            "warrant_exercise": warrant_exercise,
        }

        numeric_total = 0.0
        weight_total = 0.0
        for key, payload in sub_scores.items():
            score = payload.get("score")
            weight = float(weights.get(key, 0.0))
            if weight <= 0:
                continue
            numeric_total += float(score or 0.0) * weight
            weight_total += weight

        composite = float(numeric_total / weight_total) if weight_total > 0 else 0.0
        rating = self._rating_from_score(composite)

        raw_inputs = {
            "cik": cik_norm,
            "ticker": ticker_norm,
            "issuer_state": self._schema.get_latest_issuer_state(cik_norm),
            "offerings": self._schema.list_offerings(cik_norm),
            "registrations": self._schema.list_registrations(cik_norm),
            "warrants": self._schema.list_warrants(cik_norm),
        }

        score_payload = {
            "offering_ability": offering_ability["score"],
            "dilution_pct": dilution_pct["score"],
            "offering_frequency": offering_frequency["score"],
            "cash_need": cash_need["score"],
            "warrant_exercise_risk": warrant_exercise["score"],
        }

        return {
            "score_id": None,
            "cik": cik_norm,
            "ticker": ticker_norm,
            "score_version_id": version["version_id"],
            "weights": weights,
            "sub_scores": sub_scores,
            "score_payload": score_payload,
            "composite_score": composite,
            "rating": rating,
            "raw_inputs": raw_inputs,
        }

    def compute_dilution_rating(self, cik: str, ticker: str | None, score_version_id: str | None) -> dict[str, Any]:
        candidate = self.build_candidate_dilution_rating(cik=cik, ticker=ticker, score_version_id=score_version_id)
        weights = candidate["weights"]
        score_id = self._schema.insert_dilution_score(
            str(candidate["cik"]),
            str(candidate.get("ticker") or "") or None,
            candidate["score_payload"],
            str(candidate.get("rating") or "") or None,
            str(candidate["score_version_id"]),
            self._json_dumps(weights),
            self._json_dumps(candidate["raw_inputs"]),
        )
        persisted = dict(candidate)
        persisted["score_id"] = score_id
        return persisted
