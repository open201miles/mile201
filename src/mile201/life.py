"""Appointments and personal routines from the assistant-core library, shared by the paired devices."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi import Path as ApiPath
from pydantic import BaseModel, ConfigDict, Field

from mile201.adapters import AdapterRegistry

MODULE_ID = "assistant-core"
MEDIA = {"html": "text/html", "pdf": "application/pdf", "md": "text/markdown", "txt": "text/plain", "ics": "text/calendar"}
ROUTES = (
    ("GET", "/api/calendar/profiles"), ("GET", "/api/calendar/events"), ("GET", "/api/calendar/export"),
    ("POST", "/api/calendar/events"), ("DELETE", "/api/calendar/events/{id}"),
    ("POST", "/api/calendar/events/{id}/mirror"), ("POST", "/api/calendar/events/{id}/transfer"),
    ("POST", "/api/calendar/events/{id}/clone"),
    ("POST", "/api/calendar/events/{id}/complete"), ("POST", "/api/calendar/events/{id}/reopen"),
    ("PATCH", "/api/calendar/events/{id}/status"), ("POST", "/api/calendar/events/{id}/status"),
    ("GET", "/api/routines"), ("POST", "/api/routines"), ("PUT", "/api/routines/{id}"),
    ("DELETE", "/api/routines/{id}"), ("POST", "/api/routines/{id}/complete"),
)
View = Literal["day", "week", "month", "year"]
EventStatus = Literal["open", "done", "planned", "tentative", "cancelled"]
VALID_EVENT_STATUSES = ("open", "done", "planned", "tentative", "cancelled")
Day = Annotated[date | None, Query(alias="date")]
Calendars = Annotated[str, Query(max_length=400)]
EventId = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9-]{1,64}$")]
RoutineId = Annotated[int, ApiPath(ge=1, le=2**53 - 1)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class EventBody(_Body):
    title: str = Field(min_length=1, max_length=240)
    start_datetime: datetime
    calendar_id: str = Field(default="user", max_length=64)
    event_type: str = Field(default="termin", max_length=40)
    location: str = Field(default="", max_length=400)
    description: str = Field(default="", max_length=4000)


class TargetBody(_Body):
    target_calendar_id: str = Field(min_length=1, max_length=64)


class EventStatusBody(_Body):
    status: EventStatus


class RoutineBody(_Body):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    category: str = Field(default="Haushalt", min_length=1, max_length=80)
    priority: int = Field(default=2, ge=1, le=3)
    interval_type: str = Field(max_length=40)
    interval_value: int = Field(default=1, ge=1, le=1000)
    specific_day: str | None = Field(default=None, max_length=40)
    duration_minutes: int | None = Field(default=None, ge=0, le=100_000)
    assigned_agent: str | None = Field(default=None, max_length=200)


class LifeStore:
    def __init__(self, database_path: Path, adapters: AdapterRegistry) -> None:
        module = adapters.get_loaded_module(MODULE_ID)
        library = getattr(module, "Life", None)
        self._not_prepared = getattr(module, "ExchangeNotPrepared", ())
        self.reason_code = None if library else "calendar_module_unavailable"
        self._db_path = database_path.with_name("termine-routinen.db")
        self._life = library(self._db_path) if library else None
        self.bundle_reason = self.reason_code or (
            None if callable(getattr(self._life, "routines_for_exchange", None)) else "routine_export_unavailable"
        )

    def set_event_status(self, event_id: str, status: str) -> str:
        """Update an event status in place without deleting the entry."""
        if status not in VALID_EVENT_STATUSES:
            raise ValueError("invalid_event_status")
        if hasattr(self._life, "set_event_status"):
            return str(self._life.set_event_status(event_id, status))
        path = Path(getattr(self._life, "path", self._db_path))
        # A calendar can disappear between checking its path and opening it.
        # Let SQLite atomically require an existing file, even during a rotation.
        try:
            database = sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True)
        except sqlite3.OperationalError as exc:
            try:
                path.stat()
            except FileNotFoundError:
                raise KeyError(event_id) from exc
            raise
        now = datetime.now(timezone.utc).isoformat()
        with closing(database) as conn, conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
            ).fetchone() is None:
                raise KeyError(event_id)
            cur = conn.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, event_id),
            )
            if not cur.rowcount:
                raise KeyError(event_id)
        return status

    @contextmanager
    def use(self):
        if self._life is None:
            raise HTTPException(503, self.reason_code)
        try:
            yield self._life
        except KeyError as exc:
            raise HTTPException(404, "entry_not_found") from exc
        except self._not_prepared as exc:
            raise HTTPException(409, "routine_exchange_not_prepared") from exc
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, "invalid_entry") from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "calendar_store_unavailable") from exc


def _event(row: dict[str, Any]) -> dict[str, Any]:
    end = row.get("end_time")
    return {
        "id": row["id"], "title": row["title"], "event_type": row["category"], "calendar_id": row["calendar_id"],
        # A date without a time is an entry for the whole day.
        "start_datetime": f"{row['date']} {row['time']}:00" if row["time"] else row["date"],
        "end_datetime": f"{row['date']} {end}:00" if end else None,
        "location": row["location"], "description": row["description"], "status": row["status"],
        "is_routine": row.get("is_routine", False), "origin": "user",
    }


# Routinika Desktop's portable v1 library. A multiplier belongs to the unit, not to the weekday.
_INTERVALS = {
    "taeglich": ("täglich", 1), "woechentlich": ("wöchentlich", 1),
    "monatlich": ("monatlich", 1), "quartal": ("monatlich", 3),
    "halbjaehrlich": ("monatlich", 6), "jaehrlich": ("jährlich", 1),
}


def _routinika_bundle(rows: list[dict]) -> dict:
    items = []
    for row in rows:
        unit = _INTERVALS.get(row["interval_type"])
        value = row["interval_value"] if row["interval_value"] is not None else 1
        if not unit or type(value) is not int or not 1 <= value * unit[1] <= 365 or row["specific_day"]:
            raise HTTPException(422, "routine_schedule_not_representable")
        if not isinstance(row["name"], str) or not row["name"].strip() or len(row["name"]) > 200:
            raise HTTPException(422, "routine_title_not_representable")
        if row["description"] is not None and (
            not isinstance(row["description"], str) or len(row["description"]) > 5000
        ):
            raise HTTPException(422, "routine_description_not_representable")
        items.append({
            "id": row["exchange_id"], "title": row["name"], "description": row["description"],
            "has_time": 0, "has_recurrence": 1, "interval_type": unit[0], "interval_value": value * unit[1],
            "occurrences_per_interval": 1, "is_active": int(row["is_active"] == 1), "is_template": 0,
        })
    return {
        "schema": "routinika-bundle-v1", "exported_at": datetime.now(timezone.utc).isoformat(),
        "source": {"app": "mile201", "platform": "host"},
        "items": items, "steps": [], "today": [], "history": [], "step_completions": [], "settings": {}, "assets": [],
    }


def build_life_router(store: LifeStore) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/calendar/profiles")
    def profiles() -> dict:
        with store.use() as life:
            return {"profiles": [{key: row[key] for key in ("id", "name", "color", "count")} for row in life.calendars()]}

    @router.get("/calendar/events")
    def events(
        view: View = "month", day: Day = None, include_routines: bool = True, calendars: Calendars = "all",
        origin: Literal["all", "user", "system", "without_system", "unknown"] = "all",
    ) -> dict:
        with store.use() as life:
            found = life.events(view, day or date.today(), calendars, include_routines)
        # Every entry here belongs to the person. Appointments of the system itself do not exist yet.
        rows = [_event(row) for row in found] if origin in ("all", "user", "without_system") else []
        return {"events": rows, "count": len(rows)}

    @router.get("/calendar/export")
    def export(
        view: View = "month", day: Day = None, calendars: Calendars = "all",
        kind: Annotated[Literal["html", "pdf", "md", "txt", "ics"], Query(alias="format")] = "html",
    ) -> Response:
        selected = day or date.today()
        headers = {}
        with store.use() as life:
            report = getattr(life, "report_with_warnings", None)
            if callable(report):
                data, warnings = report(view, selected, kind, calendars)
                if warnings:
                    # Keep the download unchanged. ASCII JSON preserves Unicode and escapes control characters.
                    headers["X-Mile201-Report-Warnings"] = json.dumps(warnings, ensure_ascii=True, separators=(",", ":"))
            else:
                data = life.report(view, selected, kind, calendars)
        return Response(data, media_type=MEDIA[kind], headers=headers)

    @router.post("/calendar/events", status_code=201)
    def create_event(body: EventBody) -> dict:
        start = body.start_datetime
        with store.use() as life:
            return {"ok": True, "id": life.add_event(
                body.title, f"{start:%Y-%m-%d}", f"{start:%H:%M}", calendar_id=body.calendar_id,
                category=body.event_type, location=body.location, description=body.description)}

    # Register static status sub-routes before /{event_id}/{action} so FastAPI
    # does not capture "complete", "reopen", or "status" as a move action.
    @router.post("/calendar/events/{event_id}/complete")
    def complete_event(event_id: EventId) -> dict:
        with store.use():
            return {"ok": True, "id": event_id, "status": store.set_event_status(event_id, "done")}

    @router.post("/calendar/events/{event_id}/reopen")
    def reopen_event(event_id: EventId) -> dict:
        with store.use():
            return {"ok": True, "id": event_id, "status": store.set_event_status(event_id, "open")}

    @router.patch("/calendar/events/{event_id}/status")
    @router.post("/calendar/events/{event_id}/status")
    def update_event_status(event_id: EventId, body: EventStatusBody) -> dict:
        with store.use():
            return {"ok": True, "id": event_id, "status": store.set_event_status(event_id, body.status)}

    @router.post("/calendar/events/{event_id}/{action}")
    def move_event(event_id: EventId, action: Literal["mirror", "transfer", "clone"], body: TargetBody) -> dict:
        with store.use() as life:
            return {"ok": True, "id": life.move_event(event_id, action, body.target_calendar_id)}

    @router.delete("/calendar/events/{event_id}")
    def delete_event(event_id: EventId) -> dict:
        with store.use() as life:
            life.delete_event(event_id)
        return {"ok": True}

    @router.get("/routines/export")
    def export_routines(response: Response) -> dict:
        if store.bundle_reason:
            raise HTTPException(503, store.bundle_reason)
        with store.use() as life:
            bundle = _routinika_bundle(life.routines_for_exchange())
        response.headers["Content-Disposition"] = 'attachment; filename="routinika-bundle-v1.json"'
        return bundle

    @router.get("/routines")
    def routines() -> dict:
        with store.use() as life:
            rows = life.routines(date.today())
        return {"success": True, "routines": rows, "stats": {"total": len(rows), **{
            key: sum(row[field] for row in rows)
            for key, field in (("active", "is_active"), ("due_today", "is_due_today"), ("overdue", "is_overdue"))}}}

    @router.post("/routines", status_code=201)
    def create_routine(body: RoutineBody) -> dict:
        with store.use() as life:
            return {"success": True, "id": life.add_routine(body.model_dump(), date.today())}

    @router.put("/routines/{routine_id}")
    def update_routine(routine_id: RoutineId, body: RoutineBody) -> dict:
        with store.use() as life:
            life.update_routine(routine_id, body.model_dump())
        return {"success": True}

    @router.post("/routines/{routine_id}/complete")
    def complete_routine(routine_id: RoutineId) -> dict:
        with store.use() as life:
            return {"success": True, "next_due": life.complete_routine(routine_id, date.today())}

    @router.delete("/routines/{routine_id}")
    def delete_routine(routine_id: RoutineId) -> dict:
        with store.use() as life:
            life.delete_routine(routine_id)
        return {"success": True}

    return router
