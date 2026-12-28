"""Count approved Life sources without sending individual financial records to the GUI."""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import date, datetime

PATH = "/api/life/finance"


def approved_sections(device: str) -> frozenset[str]:
    # The finance grant already covers the two original summaries. Do not infer more.
    sections = {"accounts", "credits"}
    if device == os.environ.get("MILE201_PERSONAL_DEVICE_ID"):
        sections.add("subscriptions")
    requested = os.environ.get("MILE201_FINANCE_EXTRA_COUNTS", "").split(",")
    if len(set(requested)) == len(requested) and set(requested) <= {"mail", "household", "wishlist"}:
        sections.update(requested)
    return frozenset(sections)


def _accounts(db, columns):
    total, valid, invalid = db.execute("""
        SELECT count(*), count(balance),
        count(*) FILTER(WHERE balance IS NOT NULL AND
            (typeof(balance) NOT IN ('integer', 'real') OR abs(CAST(balance AS REAL)) > 1.7976931348623157e308))
        FROM bank_accounts
    """).fetchone()
    if invalid:
        raise ValueError
    return {"total": total, "with_balance": valid}


def _credits(db, columns):
    total, active, unknown, invalid = db.execute("""
        SELECT count(*), count(*) FILTER(WHERE active=1), count(*) FILTER(WHERE active IS NULL),
            count(*) FILTER(WHERE active NOT IN (0,1))
        FROM credit_contracts
    """).fetchone()
    if invalid:
        raise ValueError
    return {"total": total, "active": active, "unknown": unknown}


def _subscriptions(db, columns):
    verified = "bestaetigt" if "bestaetigt" in columns else "NULL"
    total, active, unknown, yes, no, invalid = db.execute(f"""
        SELECT count(*), count(*) FILTER(WHERE aktiv=1), count(*) FILTER(WHERE aktiv IS NULL),
            count(*) FILTER(WHERE aktiv=1 AND {verified}=1), count(*) FILTER(WHERE aktiv=1 AND {verified}=0),
            count(*) FILTER(WHERE aktiv NOT IN (0,1) OR {verified} NOT IN (0,1))
        FROM abo_subscriptions
    """).fetchone()
    if invalid:
        raise ValueError
    return {"total": total, "active": active, "confirmed": yes, "unconfirmed": no,
            "unverified": active - yes - no, "unknown": unknown}


def _usable_message_id(value):
    return isinstance(value, str) and bool(value) and value.isprintable() and value.strip() == value


def _mail(db, columns):
    db.execute("PRAGMA temp_store=MEMORY")
    db.create_function("life_message_id_ok", 1, _usable_message_id)
    total, unique, ignored, valid = db.execute("""
        SELECT count(*), count(DISTINCT message_id), count(*) FILTER(WHERE status='ignoriert'),
            count(*) FILTER(WHERE status IN ('neu','verarbeitet','exportiert','ignoriert')
                            AND life_message_id_ok(message_id))
        FROM financial_emails
    """).fetchone()
    if total != valid or total != unique:
        raise ValueError
    return {"total": total, "ignored": ignored}


def _household(db, columns):
    total, income, expenses = db.execute("""
        SELECT count(*), count(*) FILTER(WHERE entry_type='einnahme'),
            count(*) FILTER(WHERE entry_type='ausgabe') FROM household_finances
    """).fetchone()
    if total != income + expenses:
        raise ValueError
    return {"income": income, "expenses": expenses}


def _review_day(value) -> date:
    # The source compares calendar dates in its own local time. If a timestamp is
    # present, validate the entire value without shifting its day to this time zone.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?", value,
    ):
        raise ValueError
    return datetime.fromisoformat(value.replace("Z", "+00:00")).date()


def _wishlist(db, columns):
    total = due = 0
    today = date.today()
    for status, review in db.execute("SELECT status, review_at FROM wish_items"):
        if status == "discarded":
            continue
        if status not in {"cooling_off", "review_due", "approved", "saving", "funded"}:
            raise ValueError
        review_day = _review_day(review)
        total += 1
        if status == "cooling_off":
            due += review_day <= today
        elif status == "review_due":
            due += 1
    return {"total": total, "review_due": due}


_SOURCES = {
    "accounts": ("bank_accounts", {"balance", "balance_date"}, _accounts),
    "credits": ("credit_contracts", {"active", "monthly_payment"}, _credits),
    "subscriptions": ("abo_subscriptions", {"name", "aktiv"}, _subscriptions),
    "mail": ("financial_emails", {"message_id", "status"}, _mail),
    "household": ("household_finances", {"entry_type"}, _household),
    "wishlist": ("wish_items", {"status", "review_at"}, _wishlist),
}


def _measure(db: sqlite3.Connection, name: str) -> dict:
    table, required, collect = _SOURCES[name]
    definition = db.execute("SELECT type, sql FROM sqlite_master WHERE name=? COLLATE NOCASE", (table,)).fetchone()
    if definition is None:
        return {"state": "missing"}
    if definition[0] != "table" or not definition[1].upper().startswith("CREATE TABLE "):
        raise ValueError
    fields = db.execute(f"PRAGMA table_xinfo({table})").fetchall()
    if [(r[1].lower(), r[2].upper()) for r in fields if r[5]] != [("id", "INTEGER")]:
        raise ValueError
    columns = {r[1].lower() for r in fields}
    if not required <= columns or columns & {"username", "profile", "profile_id", "user_id"}:
        raise ValueError
    if any(field[6] for field in fields):
        raise ValueError
    return {"state": "measured", **collect(db, columns)}


def counts(db: sqlite3.Connection, sections: frozenset[str]) -> dict:
    result = {}
    for name in _SOURCES:
        if name not in sections:
            result[name] = {"state": "not_granted"}
            continue
        try:
            result[name] = _measure(db, name)
        except (ValueError, sqlite3.Error, OverflowError):
            result[name] = {"state": "unavailable"}
    return result
