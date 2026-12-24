from datetime import date

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app
from mile201.life import ROUTES

EVENT = {"title": "Dentist", "start_datetime": "2027-03-10 09:30:00", "calendar_id": "gesundheit",
         "event_type": "termin", "location": "", "description": ""}
ROUTINE = {"name": "Water the plants", "category": "Haushalt", "interval_type": "quartal", "interval_value": 1}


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
