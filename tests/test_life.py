import json
import sqlite3
from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app
from mile201.life import ROUTES

EVENT = {"title": "Dentist", "start_datetime": "2027-03-10 09:30:00", "calendar_id": "gesundheit",
         "event_type": "termin", "location": "", "description": ""}
ROUTINE = {"name": "Water the plants", "category": "Haushalt", "interval_type": "quartal", "interval_value": 1}

_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    date TEXT NOT NULL,
    time TEXT,
    duration_min INTEGER,
    location TEXT,
    description TEXT,
    recurrence TEXT,
    ics_uid TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    calendar_id TEXT NOT NULL DEFAULT 'user',
    category TEXT,
    source_calendar_id TEXT,
    source_event_id TEXT,
    link_mode TEXT,
    external_id TEXT,
    end_time TEXT,
    status TEXT NOT NULL DEFAULT 'planned'
)
"""


class _FakeLife:
    """Minimal assistant_core.Life substitute backed by the real termine-routinen.db schema."""

    def __init__(self, path):
        self.path = path
        self.deleted = []

    def _ensure(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(_EVENTS_SCHEMA)

    def add_event(self, title, day, time=None, **fields):
        self._ensure()
        event_id = "evt-1"
        now = "2027-03-01T10:00:00"
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO events (id, title, date, time, location, description, created_at, updated_at,"
                " calendar_id, category, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, title, day, time, fields.get("location", ""), fields.get("description", ""),
                 now, now, fields.get("calendar_id", "user"), fields.get("category", "termin"), "planned"),
            )
        return event_id

    def events(self, view, day, calendars="all", routines=True):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("SELECT * FROM events")]

    def delete_event(self, event_id):
        self.deleted.append(event_id)
        if not self.path.exists():
            raise KeyError(event_id)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            cur = conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
            if not cur.rowcount:
                raise KeyError(event_id)


def _page(client, headers):
    caps = client.get("/api/gui/capabilities", headers=headers).json()
    paths = {(row["method"], row["path"]): row["available"] for row in caps["endpoints"]}
    return next(row for row in caps["pages"] if row["id"] == "life"), {paths[route] for route in ROUTES}


def test_the_page_says_when_the_library_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda *_: None)
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = device_headers(client)
        assert client.get("/api/routines", headers=headers).json() == {"detail": "calendar_module_unavailable"}
        assert _page(client, headers) == (
            {"id": "life", "path": "/life", "status": "unavailable", "missing": ["calendar_module_unavailable"]}, {False})
        assert not (tmp_path / "state" / "termine-routinen.db").exists()


WARNING_HEADER = "X-Mile201-Report-Warnings"


@pytest.mark.parametrize("kind", ["pdf", "html", "md", "txt", "ics"])
def test_calendar_export_passes_hints_with_the_original_bytes(tmp_path, monkeypatch, kind):
    notes = ["Ж 会 议 🪴", 'A "line"\r\nOther: value'] if kind == "pdf" else []
    calls = []

    class Reports(_FakeLife):
        def report_with_warnings(self, *args):
            calls.append(args)
            return b"one snapshot", notes

        def report(self, *args):
            pytest.fail("The export must not render a second time")

    module = SimpleNamespace(Life=Reports)
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda _, name: module if name == "assistant-core" else None)
    with local_client(create_app(workspace=tmp_path)) as client:
        url = "/api/calendar/export"
        params = {"format": kind, "date": "2027-03-10", "view": "day", "calendars": "gesundheit"}
        unauthorized = client.get(url, params=params)
        assert unauthorized.status_code == 401 and WARNING_HEADER not in unauthorized.headers
        assert calls == []
        report = client.get(url, params=params, headers=device_headers(client))
        assert report.status_code == 200 and report.content == b"one snapshot"
        assert calls == [("day", date(2027, 3, 10), kind, "gesundheit")]
        assert report.headers["cache-control"] == "no-store"
        assert "Other" not in report.headers
        if notes:
            assert report.headers[WARNING_HEADER].isascii() and json.loads(report.headers[WARNING_HEADER]) == notes
            assert report.headers["content-type"] == "application/pdf"
        else:
            assert WARNING_HEADER not in report.headers


def test_calendar_export_still_works_with_older_library(tmp_path, monkeypatch):
    class Legacy(_FakeLife):
        def report(self, view, day, kind, calendars):
            assert (view, day, kind, calendars) == ("week", date(2027, 3, 10), "pdf", "all")
            return b"%PDF-legacy"

    module = SimpleNamespace(Life=Legacy)
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda _, name: module if name == "assistant-core" else None)
    with local_client(create_app(workspace=tmp_path)) as client:
        response = client.get("/api/calendar/export?format=pdf&view=week&date=2027-03-10", headers=device_headers(client))
        assert response.status_code == 200 and response.content == b"%PDF-legacy"
        assert WARNING_HEADER not in response.headers


def test_pdf_export_reports_missing_characters_only_for_selected_calendar(tmp_path):
    if not hasattr(getattr(pytest.importorskip("assistant_core"), "Life", None), "report_with_warnings"):
        pytest.skip("assistant-core without report warnings")
    with local_client(create_app(workspace=tmp_path)) as client:
        client.headers.update(device_headers(client))
        title = "Büro Ж 会议 Ж"
        assert client.post("/api/calendar/events", json={**EVENT, "title": title}).status_code == 201
        url = "/api/calendar/export"
        params = {"format": "pdf", "date": "2027-03-10", "view": "day"}
        report = client.get(url, params=params)
        assert report.content.startswith(b"%PDF")
        (note,) = json.loads(report.headers[WARNING_HEADER])
        assert all(note.count(char) == 1 for char in "Ж会议") and "html" in note.lower()
        assert "Büro" not in note
        other = client.get(url, params={**params, "calendars": "user"})
        assert other.content.startswith(b"%PDF") and WARNING_HEADER not in other.headers
        html = client.get(url, params={**params, "format": "html"})
        assert title in html.text and WARNING_HEADER not in html.headers


def test_calendar_and_routines(tmp_path):
    if not hasattr(pytest.importorskip("assistant_core"), "Life"):
        pytest.skip("assistant-core without calendar")
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get("/api/calendar/events").status_code == client.get("/api/routines").status_code == 401
        client.headers.update(device_headers(client))
        assert _page(client, {}) == ({"id": "life", "path": "/life", "status": "configured", "missing": []}, {True})

        event = client.post("/api/calendar/events", json=EVENT).json()["id"]
        march = {"view": "month", "date": "2027-03-01"}
        rows = client.get("/api/calendar/events", params=march).json()["events"]
        assert [(row["id"], row["start_datetime"], row["event_type"]) for row in rows] == [(event, "2027-03-10 09:30:00", "termin")]
        assert client.get("/api/calendar/events", params={**march, "calendars": "user"}).json()["count"] == 0
        assert client.get("/api/calendar/events", params={**march, "origin": "system"}).json()["count"] == 0
        moved = client.post(f"/api/calendar/events/{event}/transfer", json={"target_calendar_id": "user"})
        assert moved.json() == {"ok": True, "id": event}
        report = client.get("/api/calendar/export", params={**march, "format": "pdf"})
        assert report.content.startswith(b"%PDF") and report.headers["cache-control"] == "no-store"

        number = client.post("/api/routines", json=ROUTINE).json()["id"]
        # Another paired device of the same person sees the same entries.
        other = device_headers(client)
        assert client.get("/api/routines", headers=other).json()["stats"] == {"total": 1, "active": 1, "due_today": 1, "overdue": 0}
        today = client.get("/api/calendar/events", params={"view": "day"}).json()["events"]
        assert [(row["id"], row["start_datetime"]) for row in today] == [(f"routine_{number}", date.today().isoformat())]
        assert {row["id"]: row["count"] for row in client.get("/api/calendar/profiles").json()["profiles"]}["routinen"] == 1
        assert client.post(f"/api/routines/{number}/complete").json()["next_due"] > date.today().isoformat()
        assert client.put(f"/api/routines/{number}", json={**ROUTINE, "name": "Water"}).json() == {"success": True}

        for path in (f"/api/calendar/events/{event}", f"/api/routines/{number}"):
            assert client.delete(path).status_code == 200
            assert client.delete(path).status_code == 404
        for path, body in (
            ("/api/calendar/events", {**EVENT, "start_datetime": "soon"}),
            ("/api/calendar/events", {**EVENT, "calendar_id": "no-such-calendar"}),
            ("/api/calendar/events", {**EVENT, "title": " "}),
            ("/api/routines", {**ROUTINE, "interval_type": "weekly"}),
            ("/api/routines", {**ROUTINE, "is_active": False}),
        ):
            assert client.post(path, json=body).status_code == 422


def test_event_status_endpoints_are_separate_from_delete(tmp_path, monkeypatch):
    holder = {}

    def make_life(path):
        holder["life"] = _FakeLife(path)
        return holder["life"]

    monkeypatch.setattr(
        AdapterRegistry,
        "get_loaded_module",
        lambda self, mod_id: SimpleNamespace(Life=make_life) if mod_id == "assistant-core" else None,
    )
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.post("/api/calendar/events/evt-1/complete").status_code == 401
        assert client.post("/api/calendar/events/evt-1/reopen").status_code == 401
        assert client.patch("/api/calendar/events/evt-1/status", json={"status": "done"}).status_code == 401
        client.headers.update(device_headers(client))

        # Capabilities report the new status endpoints as available.
        assert _page(client, {}) == ({"id": "life", "path": "/life", "status": "configured", "missing": []}, {True})

        # Missing DB file returns 404 without creating a stray database.
        assert client.post("/api/calendar/events/evt-missing/complete").status_code == 404
        assert not (tmp_path / "state" / "termine-routinen.db").exists()

        event_id = client.post("/api/calendar/events", json=EVENT).json()["id"]
        assert event_id == "evt-1"

        # complete -> done, entry remains present and delete is never called.
        res = client.post(f"/api/calendar/events/{event_id}/complete")
        assert res.status_code == 200 and res.json() == {"ok": True, "id": event_id, "status": "done"}
        rows = client.get("/api/calendar/events", params={"view": "month", "date": "2027-03-01"}).json()["events"]
        assert [(r["id"], r["status"]) for r in rows] == [(event_id, "done")]
        assert holder["life"].deleted == []

        # reopen -> open.
        res = client.post(f"/api/calendar/events/{event_id}/reopen")
        assert res.status_code == 200 and res.json() == {"ok": True, "id": event_id, "status": "open"}
        rows = client.get("/api/calendar/events", params={"view": "month", "date": "2027-03-01"}).json()["events"]
        assert [(r["id"], r["status"]) for r in rows] == [(event_id, "open")]

        # PATCH and POST /status support valid kalender_core and open/done values.
        for method, target in (
            ("patch", "tentative"),
            ("patch", "cancelled"),
            ("patch", "planned"),
            ("post", "done"),
            ("post", "open"),
        ):
            r = getattr(client, method)(f"/api/calendar/events/{event_id}/status", json={"status": target})
            assert r.status_code == 200 and r.json() == {"ok": True, "id": event_id, "status": target}
        assert holder["life"].deleted == []

        # Unknown ID -> 404; invalid status / extra field / bad ID / routine ID -> 422.
        assert client.post("/api/calendar/events/evt-unknown/complete").status_code == 404
        assert client.post("/api/calendar/events/evt-unknown/reopen").status_code == 404
        assert client.patch("/api/calendar/events/evt-unknown/status", json={"status": "done"}).status_code == 404
        assert client.patch(f"/api/calendar/events/{event_id}/status", json={"status": "deleted"}).status_code == 422
        assert client.patch(f"/api/calendar/events/{event_id}/status", json={"status": "done", "extra": 1}).status_code == 422
        assert client.post("/api/calendar/events/routine_1/complete").status_code == 422

        # Delete remains strictly separate and actually removes the row.
        assert client.delete(f"/api/calendar/events/{event_id}").status_code == 200
        assert holder["life"].deleted == [event_id]
        assert client.post(f"/api/calendar/events/{event_id}/reopen").status_code == 404


@pytest.mark.parametrize("disappears, expected", [(True, 404), (False, 503)])
def test_status_open_never_creates_a_database(tmp_path, monkeypatch, disappears, expected):
    """Simulate a move or a permissions error just as the calendar opens."""
    from mile201 import life

    workspace = tmp_path / "calendar #1"
    workspace.mkdir()
    target = workspace / "state" / "termine-routinen.db"
    monkeypatch.setattr(
        AdapterRegistry, "get_loaded_module",
        lambda self, mod_id: SimpleNamespace(Life=_FakeLife) if mod_id == "assistant-core" else None,
    )
    original = sqlite3.connect
    with local_client(create_app(workspace=workspace)) as client:
        client.headers.update(device_headers(client))
        event = client.post("/api/calendar/events", json=EVENT).json()["id"]
        snapshot = target.read_bytes()
        moved = target.with_suffix(".moved")

        def open_during_change(database, *args, **kwargs):
            if disappears:
                target.rename(moved)
                return original(database, *args, **kwargs)
            raise sqlite3.OperationalError("access denied")

        # Limit the injected fault to the calendar adapter. Device auth uses the same sqlite module.
        with monkeypatch.context() as patch:
            patch.setattr(life, "sqlite3", SimpleNamespace(
                connect=open_during_change, Error=sqlite3.Error, OperationalError=sqlite3.OperationalError,
            ))
            response = client.post(f"/api/calendar/events/{event}/complete")
        assert response.status_code == expected
        assert target.exists() == (not disappears)
        assert (moved if disappears else target).read_bytes() == snapshot
