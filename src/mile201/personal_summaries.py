"""Device-scoped summaries of an explicitly approved local snapshot."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from datetime import date
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from mile201 import life_finance
from mile201.device_auth import request_device_id
from mile201.personal_counts import read_snapshot
from mile201.personal_views import page_parameters

FINANCE = "/api/personal/finance"
TAX = "/api/personal/tax"
# serialize() copies the open SQLite image. Bound memory per request.
_MAX_BYTES = 64 * 1024 * 1024
_IMAGE_SLOT = BoundedSemaphore()


def summary_reason(path: str) -> str | None:
    if path in (FINANCE, life_finance.PATH) and not callable(getattr(sqlite3.Connection, "serialize", None)):
        return "finance_snapshot_check_unavailable"
    return None


def summary_grants() -> dict[str, tuple[str, str]]:
    grants = {}
    finance = os.environ.get("MILE201_FINANCE_DEVICE_ID")
    digest = os.environ.get("MILE201_FINANCE_SNAPSHOT_SHA256", "")
    if finance and re.fullmatch("[0-9a-f]{64}", digest):
        grants[FINANCE] = (finance, digest)
        grants[life_finance.PATH] = (finance, digest)
    tax = os.environ.get("MILE201_TAX_DEVICE_ID")
    profile = os.environ.get("MILE201_TAX_PROFILE", "")
    if tax and profile and profile == profile.strip() and profile.isprintable():
        grants[TAX] = (tax, profile)
    return grants


def _present(db: sqlite3.Connection, table: str, required: set[str]) -> bool:
    row = db.execute("SELECT type, sql FROM sqlite_schema WHERE name = ? COLLATE NOCASE", (table,)).fetchone()
    if not row:
        return False
    if row[0] != "table" or not row[1].upper().startswith("CREATE TABLE "):
        raise ValueError
    columns = {col[1].lower() for col in db.execute(f"PRAGMA table_xinfo({table})") if col[6] == 0}
    if "username" not in required and columns & {"username", "profile", "profile_id", "user_id"}:
        # A profiled finance source requires its own mapping contract.
        raise ValueError
    if not required <= columns:
        raise ValueError
    return True


def _amount(value: Any) -> float | None:
    if value is not None and (not isinstance(value, (float, int)) or not math.isfinite(value)):
        raise ValueError
    return value


def _approved(db: sqlite3.Connection, digest: str) -> bool:
    # Hash the same read transaction as the SELECTs. Never reopen the path for hashing.
    size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
    if size > _MAX_BYTES:
        return False
    with _IMAGE_SLOT:
        return hashlib.sha256(db.serialize()).hexdigest() == digest


def _finance(db: sqlite3.Connection, digest: str, limit: int, offset: int) -> dict | None:
    if not _approved(db, digest):
        return None
    accounts = _present(db, "bank_accounts", {"id", "balance", "balance_date"})
    credits = _present(db, "credit_contracts", {"id", "active", "monthly_payment"})
    queries = []
    if accounts:
        queries.append("SELECT 0 AS kind, id, balance, balance_date FROM bank_accounts")
    if credits:
        queries.append("SELECT 1 AS kind, id, monthly_payment, active FROM credit_contracts")
    if not queries:
        return None
    query = " UNION ALL ".join(queries)
    total = db.execute(f"SELECT count(*) FROM ({query})").fetchone()[0]
    items = []
    for kind, _, amount, detail in db.execute(query + " ORDER BY 1, 2 LIMIT ? OFFSET ?", (limit, offset)):
        if kind == 0:
            stamp = None
            if isinstance(detail, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", detail):
                stamp = date.fromisoformat(detail).isoformat()
            items.append({"kind": "account", "balance": _amount(amount), "as_of": stamp})
        else:
            if detail not in (0, 1, None):
                raise ValueError
            items.append({"kind": "credit", "monthly_payment": _amount(amount),
                          "active": None if detail is None else bool(detail)})
    return {"accounts": accounts, "credits": credits, "items": items, "total": total}


def _tax(db: sqlite3.Connection, profile: str, limit: int, offset: int) -> dict | None:
    counts: dict[int, dict] = {}
    sources = {}
    for key, table in (("documents", "steuer_dokumente"), ("entries", "steuer_posten")):
        sources[key] = _present(db, table, {"username", "steuerjahr"})
        if not sources[key]:
            continue
        rows = db.execute(f"SELECT steuerjahr, count(*) FROM {table} "
                          "WHERE typeof(username) = 'text' AND username COLLATE BINARY = ? "
                          "GROUP BY steuerjahr", (profile,))
        for year, count in rows:
            if type(year) is not int or not 1000 <= year <= 9999:
                return None
            counts.setdefault(year, {"year": year})[key] = count
    if not any(sources.values()):
        return None
    items = []
    for year in sorted(counts, reverse=True)[offset:offset + limit]:
        item = counts[year]
        for key, available in sources.items():
            item.setdefault(key, 0 if available else None)
        items.append(item)
    return {**sources, "items": items, "total": len(counts)}


def build_summary_router(state: Path, grants: dict[str, tuple[str, str]]) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def read(request: Request, path: str) -> dict[str, Any]:
        device, scope = grants[path]
        if request_device_id(request) != device:
            raise HTTPException(404, "not_available")
        reason = summary_reason(path)
        if reason:
            raise HTTPException(503, reason)
        limit, offset = page_parameters(request)
        select = _finance if path == FINANCE else _tax
        try:
            result = read_snapshot(state, lambda db: select(db, scope, limit, offset))
        except (ValueError, OverflowError):
            result = None
        if result is None:
            raise HTTPException(503, "not_available")
        return {**result, "limit": limit, "offset": offset,
                "next_offset": offset + limit if offset + limit < result["total"] else None}

    if FINANCE in grants:
        @router.get(FINANCE)
        def finance(request: Request) -> dict:
            return read(request, FINANCE)

    if life_finance.PATH in grants:
        device, digest = grants[life_finance.PATH]
        sections = life_finance.approved_sections(device)

        @router.get(life_finance.PATH)
        def totals(request: Request) -> dict:
            if request_device_id(request) != device:
                raise HTTPException(404, "not_available")
            if reason := summary_reason(life_finance.PATH):
                raise HTTPException(503, reason)
            if request.query_params:
                raise HTTPException(400, "invalid_query")
            result = read_snapshot(state, lambda db: life_finance.counts(db, sections) if _approved(db, digest) else None)
            if result is None:
                raise HTTPException(503, "not_available")
            return result

    if TAX in grants:
        @router.get(TAX)
        def tax(request: Request) -> dict:
            return read(request, TAX)

    return router
