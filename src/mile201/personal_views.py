"""Device-scoped, read-only pages over a static personal migration snapshot."""

import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from mile201.device_auth import request_device_id
from mile201.personal_counts import read_snapshot

CONTACTS = "/api/personal/contacts"
SUBSCRIPTIONS = "/api/personal/subscriptions"
ROUTES = (CONTACTS, SUBSCRIPTIONS)


def _text(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 512:
        return value.strip() or None
    return None


def _contact(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "name": _text(row["name"]), "email": _text(row["email"]),
            "phone": _text(row["phone_mobile"]) or _text(row["phone"]), "organization": _text(row["organization"])}


def _subscription(row: sqlite3.Row) -> dict[str, Any]:
    amount = row["betrag_monatlich"]
    status = None
    if row["aktiv"] == 0:
        status = "inactive"
    elif row["aktiv"] == 1:
        status = {0: "unconfirmed", 1: "confirmed"}.get(row["bestaetigt"])
    return {"id": row["id"], "name": _text(row["name"]), "provider": _text(row["anbieter"]),
            "amount": amount if isinstance(amount, (int, float)) and math.isfinite(amount) else None,
            "currency": None, "interval": _text(row["zahlungsintervall"]), "status": status}


def _page(db: sqlite3.Connection, *, contacts: bool, limit: int, offset: int) -> dict[str, Any] | None:
    table = "contacts" if contacts else "abo_subscriptions"
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table' AND sql LIKE 'CREATE TABLE %'",
                      (table,)).fetchone():
        return None
    info = db.execute(f"PRAGMA table_info({table})").fetchall()
    if [(row[1], row[2].upper()) for row in info if row[5]] != [("id", "INTEGER")]:
        return None
    columns = {row[1] for row in info}
    if not {"id", "name", "is_active" if contacts else "aktiv"} <= columns:
        return None
    # Only these fixed provider fields may reach the page. No notes, links or raw row objects.
    fields = ("email", "phone_mobile", "phone", "organization") if contacts else (
        "anbieter", "betrag_monatlich", "zahlungsintervall", "bestaetigt", "aktiv",
    )
    projection = ", ".join(field if field in columns else f"NULL AS {field}" for field in fields)
    where = " WHERE is_active = 1" if contacts else ""
    total = db.execute(f"SELECT count(*) FROM {table}{where}").fetchone()[0]
    db.row_factory = sqlite3.Row
    rows = db.execute(f"SELECT id, name, {projection} FROM {table}{where} ORDER BY id LIMIT ? OFFSET ?",
                      (limit, offset)).fetchall()
    if any(type(row["id"]) is not int or abs(row["id"]) > 2**53 - 1 for row in rows):
        return None
    render = _contact if contacts else _subscription
    return {"items": [render(row) for row in rows], "total": total, "limit": limit, "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None}


def page_parameters(request: Request) -> tuple[int, int]:
    params = request.query_params
    if any(key not in {"limit", "offset"} or len(params.getlist(key)) != 1
           or not re.fullmatch(r"[0-9]{1,10}", value) for key, value in params.items()):
        raise HTTPException(400, "invalid_page")
    limit, offset = int(params.get("limit", "50")), int(params.get("offset", "0"))
    if not 1 <= limit <= 100:
        raise HTTPException(400, "invalid_page")
    return limit, offset


def build_personal_router(state: Path, device: str) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def read(request: Request, *, contacts: bool) -> dict[str, Any]:
        if request_device_id(request) != device:
            raise HTTPException(404, "not_available")
        limit, offset = page_parameters(request)
        result = read_snapshot(state, lambda db: _page(db, contacts=contacts, limit=limit, offset=offset))
        if result is None:
            raise HTTPException(503, "not_available")
        return result

    @router.get(CONTACTS)
    def contacts(request: Request) -> dict[str, Any]:
        return read(request, contacts=True)

    @router.get(SUBSCRIPTIONS)
    def subscriptions(request: Request) -> dict[str, Any]:
        return read(request, contacts=False)

    return router
