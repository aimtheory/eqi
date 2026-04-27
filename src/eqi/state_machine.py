from __future__ import annotations

from dataclasses import asdict, is_dataclass
import json
import sqlite3
from datetime import date, datetime
from typing import Any

from eqi.dilution_schema import DilutionSchema


_OFFERING_TERMINAL_STATES = {"COMPLETED", "WITHDRAWN"}
_REGISTRATION_TERMINAL_STATES = {"EXPIRED", "FULLY_DRAWN"}
_WARRANT_TERMINAL_STATES = {"EXERCISED", "EXPIRED"}


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_form_type(form_type: Any) -> str:
    return _normalize_text(form_type).upper().replace(" ", "")


def _maybe_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _maybe_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _now_ts() -> int:
    return int(datetime.utcnow().timestamp())


def _maybe_date(value: Any) -> date | None:
    text = _normalize_text(value)
    if not text:
        return None
    for candidate in (text[:10], text):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            continue
    try:
        return datetime.strptime(text, "%b %d, %Y").date()
    except ValueError:
        return None


def _date_is_past(value: Any, *, reference: date | None = None) -> bool:
    parsed = _maybe_date(value)
    if not parsed:
        return False
    return parsed <= (reference or date.today())


def _load_json_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if is_dataclass(value) and not isinstance(value, type):
        return dict(vars(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"raw": value}
        return parsed if isinstance(parsed, dict) else {"raw": parsed}
    if hasattr(value, "facts"):
        return _load_json_dict(getattr(value, "__dict__", {}))
    if hasattr(value, "__dict__"):
        return dict(value.__dict__)
    return {"raw": value}


def _normalize_facts(extracted_facts: Any) -> dict[str, Any]:
    payload = _load_json_dict(extracted_facts)
    facts: dict[str, Any] = {}
    raw_facts = payload.get("facts")
    if isinstance(raw_facts, list):
        for fact in raw_facts:
            if is_dataclass(fact) and not isinstance(fact, type):
                fact = dict(vars(fact))
            if not isinstance(fact, dict):
                continue
            field = _normalize_text(fact.get("field"))
            if field:
                facts[field] = fact.get("value")
    for key, value in payload.items():
        if key in {"facts", "overall_confidence", "extraction_method", "accession", "form_type"}:
            continue
        if key not in facts:
            facts[key] = value
    return facts


def _audit_payload(*, event: str, accession: str | None, form_type: str | None, filed_date: str | None, extracted_facts: Any) -> str:
    payload = _load_json_dict(extracted_facts)
    history = payload.get("state_machine_events")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "event": event,
            "accession": _normalize_text(accession) or None,
            "form_type": _normalize_text(form_type) or None,
            "filed_date": _normalize_text(filed_date) or None,
            "recorded_at": _now_ts(),
        }
    )
    payload["state_machine_events"] = history
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _open_transaction(schema: DilutionSchema, op):
    def wrapped() -> Any:
        conn = schema._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = op(conn)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise

    return schema._retry_locked_write(wrapped)


class _BaseStateMachine:
    def __init__(self, schema: DilutionSchema) -> None:
        self._schema = schema

    def _fetch_one(self, conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _fetch_all(self, conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


class OfferingStateMachine(_BaseStateMachine):
    def process_filing(
        self,
        cik: str,
        accession: str,
        form_type: str,
        filed_date: str | None,
        extracted_facts: Any,
    ) -> int | None:
        cik_norm = _normalize_text(cik)
        accession_norm = _normalize_text(accession)
        form_norm = _normalize_form_type(form_type)
        facts = _normalize_facts(extracted_facts)
        if not cik_norm or not accession_norm or not form_norm:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            existing = self._fetch_one(conn, "SELECT * FROM offerings WHERE accession = ? ORDER BY updated_at DESC, offering_id DESC LIMIT 1", (accession_norm,))
            latest_open = self._fetch_one(
                conn,
                """
                SELECT *
                FROM offerings
                WHERE cik = ? AND status NOT IN ('COMPLETED', 'WITHDRAWN')
                ORDER BY updated_at DESC, offering_id DESC
                LIMIT 1
                """,
                (cik_norm,),
            )

            withdrawal_signal = form_norm in {"RW", "S-1WITHDRAWN"} or bool(facts.get("withdrawn") or facts.get("withdrawal"))
            completion_signal = form_norm == "8-K" and bool(
                facts.get("completion") or facts.get("completed") or facts.get("offering_completed") or facts.get("closing")
            )
            effect_signal = bool(facts.get("effective") or facts.get("effect_declared") or facts.get("registration_effective"))
            prospectus_signal = form_norm.startswith("424B") or bool(facts.get("prospectus_terms") or facts.get("prospectus"))

            if existing:
                offering_id = int(existing["offering_id"])
                status = _normalize_text(existing.get("status"))
                if status in _OFFERING_TERMINAL_STATES:
                    return offering_id
                if withdrawal_signal:
                    self._schema._conn.execute(
                        "UPDATE offerings SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                        ("WITHDRAWN", _audit_payload(event="withdrawn", accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts), _now_ts(), offering_id),
                    )
                    return offering_id
                if completion_signal:
                    self._schema._conn.execute(
                        "UPDATE offerings SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                        ("COMPLETED", _audit_payload(event="completed", accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts), _now_ts(), offering_id),
                    )
                    return offering_id
                if effect_signal and status != "EFFECTIVE":
                    self._schema._conn.execute(
                        "UPDATE offerings SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                        ("EFFECTIVE", _audit_payload(event="effective", accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts), _now_ts(), offering_id),
                    )
                    return offering_id
                if prospectus_signal:
                    self._schema._conn.execute(
                        "UPDATE offerings SET extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                        (_audit_payload(event="prospectus_terms", accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts), _now_ts(), offering_id),
                    )
                return offering_id

            if withdrawal_signal:
                status = "WITHDRAWN"
            elif completion_signal:
                status = "COMPLETED"
            elif effect_signal:
                status = "EFFECTIVE"
            elif form_norm == "S-1/A":
                status = "AMENDED"
            else:
                status = "FILED"

            prior_id = latest_open["offering_id"] if form_norm == "S-1/A" and latest_open else None
            payload = _audit_payload(event=status.lower(), accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts)
            cur = conn.execute(
                """
                INSERT INTO offerings (
                    cik, ticker, accession, form_type, filed_date, status,
                    shares_offered, price_per_share, gross_proceeds, net_proceeds,
                    prior_offering_id, extracted_facts_json, confidence, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    _normalize_text((existing or latest_open or {}).get("ticker")) or None,
                    accession_norm,
                    form_norm,
                    filed_date,
                    status,
                    _maybe_float(facts.get("offering_shares")),
                    _maybe_float(facts.get("offering_price") or facts.get("price_per_share")),
                    _maybe_float(facts.get("gross_proceeds")),
                    _maybe_float(facts.get("net_proceeds")),
                    prior_id,
                    payload,
                    _maybe_float(facts.get("confidence") or facts.get("overall_confidence")),
                    _now_ts(),
                    _now_ts(),
                ),
            )
            return int(cur.lastrowid or 0)

        return _open_transaction(self._schema, op)

    def get_offering_state(self, offering_id: int) -> dict[str, Any] | None:
        return self._schema.get_offering_by_id(int(offering_id))

    def amend_offering(self, prior_offering_id: int, new_accession: str, new_terms: Any) -> int | None:
        prior = self._schema.get_offering_by_id(int(prior_offering_id))
        if not prior:
            return None
        return self.process_filing(
            cik=str(prior["cik"]),
            accession=new_accession,
            form_type="S-1/A",
            filed_date=str(prior.get("filed_date") or ""),
            extracted_facts={"facts": new_terms if isinstance(new_terms, list) else [], "new_terms": new_terms, "prior_offering_id": prior_offering_id},
        )

    def complete_offering(self, offering_id: int, completion_data: Any) -> int | None:
        offering = self._schema.get_offering_by_id(int(offering_id))
        if not offering:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            conn.execute(
                "UPDATE offerings SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                (
                    "COMPLETED",
                    _audit_payload(event="completed", accession=offering.get("accession"), form_type=offering.get("form_type"), filed_date=offering.get("filed_date"), extracted_facts=completion_data),
                    int(datetime.utcnow().timestamp()),
                    int(offering_id),
                ),
            )
            return int(offering_id)

        return _open_transaction(self._schema, op)

    def withdraw_offering(self, offering_id: int) -> int | None:
        offering = self._schema.get_offering_by_id(int(offering_id))
        if not offering:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            conn.execute(
                "UPDATE offerings SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE offering_id = ?",
                (
                    "WITHDRAWN",
                    _audit_payload(event="withdrawn", accession=offering.get("accession"), form_type=offering.get("form_type"), filed_date=offering.get("filed_date"), extracted_facts=offering),
                    int(datetime.utcnow().timestamp()),
                    int(offering_id),
                ),
            )
            return int(offering_id)

        return _open_transaction(self._schema, op)


class RegistrationStateMachine(_BaseStateMachine):
    def process_filing(
        self,
        cik: str,
        accession: str,
        form_type: str,
        filed_date: str | None,
        extracted_facts: Any,
    ) -> int | None:
        cik_norm = _normalize_text(cik)
        accession_norm = _normalize_text(accession)
        form_norm = _normalize_form_type(form_type)
        facts = _normalize_facts(extracted_facts)
        if not cik_norm or not accession_norm or not form_norm:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            existing = self._fetch_one(conn, "SELECT * FROM registrations WHERE accession = ? ORDER BY updated_at DESC, registration_id DESC LIMIT 1", (accession_norm,))
            latest_open = self._fetch_one(
                conn,
                """
                SELECT *
                FROM registrations
                WHERE cik = ? AND status NOT IN ('EXPIRED', 'FULLY_DRAWN')
                ORDER BY updated_at DESC, registration_id DESC
                LIMIT 1
                """,
                (cik_norm,),
            )

            expiration_date = _normalize_text(facts.get("expiration_date") or facts.get("expiration")) or None
            effect_signal = bool(facts.get("effective") or facts.get("effect_declared") or facts.get("registration_effective"))
            takedown_shares = _maybe_float(facts.get("shares_drawn") or facts.get("takedown_shares") or facts.get("amount_drawn"))
            completion_signal = bool(facts.get("completion") or facts.get("completed") or facts.get("fully_drawn"))

            if existing:
                registration_id = int(existing["registration_id"])
                status = _normalize_text(existing.get("status"))
                if status in _REGISTRATION_TERMINAL_STATES:
                    return registration_id
                if effect_signal and status != "ACTIVE":
                    conn.execute(
                        "UPDATE registrations SET status = ?, effective_date = COALESCE(effective_date, ?), extracted_facts_json = ?, updated_at = ? WHERE registration_id = ?",
                        (
                            "EFFECTIVE",
                            filed_date,
                            _audit_payload(event="effective", accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts),
                            _now_ts(),
                            registration_id,
                        ),
                    )
                    return registration_id
                if takedown_shares is not None:
                    return self.record_takedown(registration_id, takedown_shares)
                if completion_signal:
                    return self._set_registration_status(conn, registration_id, "FULLY_DRAWN" if self._remaining_amount(existing) <= 0 else "ACTIVE", facts, accession_norm, form_norm, filed_date)
                if expiration_date and _date_is_past(expiration_date):
                    return self.expire_registration(registration_id)
                return registration_id

            total_shares = _maybe_float(facts.get("total_shares_registered") or facts.get("registered_shares") or facts.get("amount_registered"))
            remaining = _maybe_float(facts.get("shares_remaining") or facts.get("amount_remaining"))
            if remaining is None:
                remaining = total_shares
            status = "EFFECTIVE" if effect_signal else "FILED"
            if completion_signal and remaining is not None and remaining <= 0:
                status = "FULLY_DRAWN"
            payload = _audit_payload(event=status.lower(), accession=accession_norm, form_type=form_norm, filed_date=filed_date, extracted_facts=extracted_facts)
            cur = conn.execute(
                """
                INSERT INTO registrations (
                    cik, ticker, accession, form_type, filed_date, status,
                    total_shares_registered, shares_remaining, effective_date, expiration_date,
                    extracted_facts_json, confidence, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    _normalize_text((existing or latest_open or {}).get("ticker")) or None,
                    accession_norm,
                    form_norm,
                    filed_date,
                    status,
                    total_shares,
                    remaining,
                    filed_date if effect_signal else None,
                    expiration_date,
                    payload,
                    _maybe_float(facts.get("confidence") or facts.get("overall_confidence")),
                    _now_ts(),
                    _now_ts(),
                ),
            )
            return int(cur.lastrowid or 0)

        return _open_transaction(self._schema, op)

    def _remaining_amount(self, registration: dict[str, Any]) -> float:
        remaining = _maybe_float(registration.get("shares_remaining"))
        if remaining is None:
            remaining = _maybe_float(registration.get("total_shares_registered")) or 0.0
        return remaining

    def _set_registration_status(
        self,
        conn: sqlite3.Connection,
        registration_id: int,
        status: str,
        facts: dict[str, Any],
        accession: str,
        form_type: str,
        filed_date: str | None,
    ) -> int:
        conn.execute(
            "UPDATE registrations SET status = ?, extracted_facts_json = ?, updated_at = ? WHERE registration_id = ?",
            (
                status,
                _audit_payload(event=status.lower(), accession=accession, form_type=form_type, filed_date=filed_date, extracted_facts=facts),
                _now_ts(),
                int(registration_id),
            ),
        )
        return int(registration_id)

    def get_registration_state(self, registration_id: int) -> dict[str, Any] | None:
        return self._schema.get_registration_by_id(int(registration_id))

    def record_takedown(self, registration_id: int, shares_drawn: float) -> int | None:
        registration = self._schema.get_registration_by_id(int(registration_id))
        if not registration:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            current = self._schema.get_registration_by_id(int(registration_id)) or {}
            remaining = self._remaining_amount(current)
            new_remaining = max(0.0, remaining - max(0.0, float(shares_drawn)))
            status = "FULLY_DRAWN" if new_remaining <= 0 else "ACTIVE"
            conn.execute(
                "UPDATE registrations SET status = ?, shares_remaining = ?, extracted_facts_json = ?, updated_at = ? WHERE registration_id = ?",
                (
                    status,
                    new_remaining,
                    _audit_payload(event="takedown", accession=current.get("accession"), form_type=current.get("form_type"), filed_date=current.get("filed_date"), extracted_facts={"shares_drawn": shares_drawn, "prior_remaining": remaining}),
                    _now_ts(),
                    int(registration_id),
                ),
            )
            return int(registration_id)

        return _open_transaction(self._schema, op)

    def expire_registration(self, registration_id: int) -> int | None:
        registration = self._schema.get_registration_by_id(int(registration_id))
        if not registration:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            conn.execute(
                "UPDATE registrations SET status = ?, shares_remaining = ?, updated_at = ?, extracted_facts_json = ? WHERE registration_id = ?",
                (
                    "EXPIRED",
                    0.0,
                    _now_ts(),
                    _audit_payload(event="expired", accession=registration.get("accession"), form_type=registration.get("form_type"), filed_date=registration.get("filed_date"), extracted_facts=registration),
                    int(registration_id),
                ),
            )
            return int(registration_id)

        return _open_transaction(self._schema, op)


class WarrantStateMachine(_BaseStateMachine):
    def _find_warrant(self, conn: sqlite3.Connection, cik: str, accession: str) -> dict[str, Any] | None:
        return self._fetch_one(
            conn,
            "SELECT * FROM warrants WHERE cik = ? AND accession = ? ORDER BY updated_at DESC, warrant_id DESC LIMIT 1",
            (cik, accession),
        )

    def process_issuance(self, cik: str, accession: str, warrant_data: Any) -> int | None:
        cik_norm = _normalize_text(cik)
        accession_norm = _normalize_text(accession)
        facts = _normalize_facts(warrant_data)
        if not cik_norm or not accession_norm:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            existing = self._find_warrant(conn, cik_norm, accession_norm)
            payload = _audit_payload(event="issuance", accession=accession_norm, form_type=_normalize_text(facts.get("form_type")), filed_date=_normalize_text(facts.get("issued_date")), extracted_facts=warrant_data)
            issued_date = _normalize_text(facts.get("issued_date") or facts.get("filed_date")) or None
            shares_underlying = _maybe_float(facts.get("shares_underlying") or facts.get("warrants_amount") or facts.get("amount"))
            exercise_price = _maybe_float(facts.get("exercise_price") or facts.get("warrant_exercise_price"))
            expiration_date = _normalize_text(facts.get("expiration_date") or facts.get("expiration")) or None
            intrinsic_value = _maybe_float(facts.get("intrinsic_value"))
            confidence = _maybe_float(facts.get("confidence") or facts.get("overall_confidence"))
            if existing:
                conn.execute(
                    """
                    UPDATE warrants
                    SET ticker = COALESCE(?, ticker), issued_date = COALESCE(?, issued_date), status = ?,
                        shares_underlying = COALESCE(?, shares_underlying), exercise_price = COALESCE(?, exercise_price),
                        expiration_date = COALESCE(?, expiration_date), intrinsic_value = COALESCE(?, intrinsic_value),
                        extracted_facts_json = ?, confidence = COALESCE(?, confidence), updated_at = ?
                    WHERE warrant_id = ?
                    """,
                    (
                        _normalize_text((existing or {}).get("ticker")) or None,
                        issued_date,
                        "OUTSTANDING",
                        shares_underlying,
                        exercise_price,
                        expiration_date,
                        intrinsic_value,
                        payload,
                        confidence,
                        _now_ts(),
                        int(existing["warrant_id"]),
                    ),
                )
                return int(existing["warrant_id"])
            cur = conn.execute(
                """
                INSERT INTO warrants (
                    cik, ticker, accession, issued_date, status, shares_underlying,
                    exercise_price, expiration_date, intrinsic_value, extracted_facts_json,
                    confidence, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    _normalize_text((existing or {}).get("ticker")) or None,
                    accession_norm,
                    issued_date,
                    "OUTSTANDING",
                    shares_underlying,
                    exercise_price,
                    expiration_date,
                    intrinsic_value,
                    payload,
                    confidence,
                    _now_ts(),
                    _now_ts(),
                ),
            )
            return int(cur.lastrowid or 0)

        return _open_transaction(self._schema, op)

    def process_exercise(self, cik: str, accession: str, shares_exercised: float) -> int | None:
        cik_norm = _normalize_text(cik)
        accession_norm = _normalize_text(accession)
        if not cik_norm or not accession_norm:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            warrant = self._find_warrant(conn, cik_norm, accession_norm)
            if not warrant:
                return None
            remaining = max(0.0, (_maybe_float(warrant.get("shares_underlying")) or 0.0) - max(0.0, float(shares_exercised)))
            status = "EXERCISED" if remaining <= 0 else "OUTSTANDING"
            conn.execute(
                "UPDATE warrants SET shares_underlying = ?, status = ?, extracted_facts_json = ?, updated_at = ? WHERE warrant_id = ?",
                (
                    remaining,
                    status,
                    _audit_payload(event="exercise", accession=accession_norm, form_type=warrant.get("issued_date") and "8-K", filed_date=warrant.get("issued_date"), extracted_facts={"shares_exercised": shares_exercised, "prior_remaining": warrant.get("shares_underlying")}),
                    _now_ts(),
                    int(warrant["warrant_id"]),
                ),
            )
            return int(warrant["warrant_id"])

        return _open_transaction(self._schema, op)

    def process_expiration(self, cik: str, expiration_date: str) -> int:
        cik_norm = _normalize_text(cik)
        if not cik_norm:
            return 0

        def op(conn: sqlite3.Connection) -> int:
            rows = self._fetch_all(
                conn,
                "SELECT * FROM warrants WHERE cik = ? AND status NOT IN ('EXERCISED', 'EXPIRED')",
                (cik_norm,),
            )
            updated = 0
            for row in rows:
                row_expiration = _normalize_text(row.get("expiration_date"))
                if row_expiration and row_expiration != _normalize_text(expiration_date):
                    continue
                conn.execute(
                    "UPDATE warrants SET shares_underlying = ?, status = ?, extracted_facts_json = ?, updated_at = ? WHERE warrant_id = ?",
                    (
                        0.0,
                        "EXPIRED",
                        _audit_payload(event="expired", accession=row.get("accession"), form_type=row.get("issued_date") and "WARRANT", filed_date=row.get("issued_date"), extracted_facts={"expiration_date": expiration_date, "prior_remaining": row.get("shares_underlying")}),
                        _now_ts(),
                        int(row["warrant_id"]),
                    ),
                )
                updated += 1
            return updated

        return _open_transaction(self._schema, op)

    def get_warrant_inventory(self, cik: str) -> dict[str, Any]:
        cik_norm = _normalize_text(cik)
        if not cik_norm:
            return {"cik": cik_norm, "outstanding_warrants_count": 0, "warrants_remaining": 0.0, "items": []}

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            rows = self._fetch_all(
                conn,
                "SELECT * FROM warrants WHERE cik = ? AND status NOT IN ('EXERCISED', 'EXPIRED') ORDER BY updated_at DESC, warrant_id DESC",
                (cik_norm,),
            )
            remaining = sum(max(0.0, _maybe_float(row.get("shares_underlying")) or 0.0) for row in rows)
            return {
                "cik": cik_norm,
                "outstanding_warrants_count": len(rows),
                "warrants_remaining": remaining,
                "items": rows,
            }

        return _open_transaction(self._schema, op)


class ConvertibleStateMachine(_BaseStateMachine):
    def _find_convertible(self, conn: sqlite3.Connection, cik: str, accession: str) -> dict[str, Any] | None:
        return self._fetch_one(
            conn,
            "SELECT * FROM convertibles WHERE cik = ? AND accession = ? ORDER BY updated_at DESC, convertible_id DESC LIMIT 1",
            (cik, accession),
        )

    def process_issuance(
        self,
        cik: str,
        accession: str,
        convertible_data: Any,
        *,
        issued_date: str | None = None,
    ) -> int | None:
        cik_norm = _normalize_text(cik)
        accession_norm = _normalize_text(accession)
        facts = _normalize_facts(convertible_data)
        if not cik_norm or not accession_norm:
            return None

        principal_amount = _maybe_float(facts.get("principal_amount") or facts.get("convertible_principal"))
        conversion_price = _maybe_float(facts.get("conversion_price") or facts.get("convertible_conversion_price"))
        conversion_ratio = _maybe_float(facts.get("conversion_ratio"))
        maturity_date = _normalize_text(facts.get("maturity_date") or facts.get("maturity")) or None
        issuance_date = _normalize_text(issued_date or facts.get("issued_date") or facts.get("filed_date")) or None
        confidence = _maybe_float(facts.get("confidence") or facts.get("overall_confidence"))
        if principal_amount is None and conversion_price is None and conversion_ratio is None and maturity_date is None:
            return None

        def op(conn: sqlite3.Connection) -> int | None:
            existing = self._find_convertible(conn, cik_norm, accession_norm)
            payload = _audit_payload(
                event="issuance",
                accession=accession_norm,
                form_type=_normalize_text(facts.get("form_type")),
                filed_date=issuance_date,
                extracted_facts=convertible_data,
            )
            if existing:
                conn.execute(
                    """
                    UPDATE convertibles
                    SET ticker = COALESCE(?, ticker), issued_date = COALESCE(?, issued_date),
                        principal_amount = COALESCE(?, principal_amount), conversion_price = COALESCE(?, conversion_price),
                        conversion_ratio = COALESCE(?, conversion_ratio), maturity_date = COALESCE(?, maturity_date),
                        extracted_facts_json = ?, confidence = COALESCE(?, confidence), updated_at = ?
                    WHERE convertible_id = ?
                    """,
                    (
                        _normalize_text((existing or {}).get("ticker")) or None,
                        issuance_date,
                        principal_amount,
                        conversion_price,
                        conversion_ratio,
                        maturity_date,
                        payload,
                        confidence,
                        _now_ts(),
                        int(existing["convertible_id"]),
                    ),
                )
                return int(existing["convertible_id"])
            cur = conn.execute(
                """
                INSERT INTO convertibles (
                    cik, ticker, accession, issued_date, principal_amount, conversion_price,
                    conversion_ratio, maturity_date, extracted_facts_json, confidence, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    _normalize_text((existing or {}).get("ticker")) or None,
                    accession_norm,
                    issuance_date,
                    principal_amount,
                    conversion_price,
                    conversion_ratio,
                    maturity_date,
                    payload,
                    confidence,
                    _now_ts(),
                    _now_ts(),
                ),
            )
            return int(cur.lastrowid or 0)

        return _open_transaction(self._schema, op)
