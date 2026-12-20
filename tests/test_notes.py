import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app

NOTES = "/api/notes"


def _note(**overrides):
    return {
        "title": "Gedanke",
        "content": "Erste Zeile\nZweite Zeile",
        "category": "Alltag",
        "entry_type": "note",
        "source": "web",
        **overrides,
    }


def _device_path(client, auth):
    device = client.get("/api/device-auth/me", headers=auth).json()["id"]
    database = client.app.state.db.path
    return database.with_name(database.name + ".notes") / device / "notes.db"


def test_missing_public_notes_library_is_reported_without_creating_data(tmp_path):
    app = create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))
    with local_client(app) as client:
        auth = device_headers(client)
        assert client.get("/health").status_code == 200
        assert client.get(NOTES).status_code == 401
        unavailable = client.get(NOTES, headers=auth)
        assert unavailable.status_code == 503
        assert unavailable.json() == {"detail": "notes_module_unavailable"}
        assert client.post(NOTES, headers=auth, json=_note()).status_code == 503
        assert not _device_path(client, auth).parent.parent.exists()
        caps = client.get("/api/gui/capabilities", headers=auth).json()
        page = next(item for item in caps["pages"] if item["id"] == "notes")
        assert page == {
            "id": "notes", "path": "/notizen", "status": "unavailable", "missing": ["notes_module_unavailable"],
        }
        assert not next(item for item in caps["endpoints"] if item["path"] == NOTES)["available"]


def test_native_notes_store_preserves_device_scope_archive_and_search_over_restart(tmp_path):
    public = pytest.importorskip("llm_note")
    app = create_app(workspace=tmp_path, adapters=AdapterRegistry(profile="marker"))
    with local_client(app) as client:
        alice, bob = device_headers(client), device_headers(client)
        alice_db, bob_db = _device_path(client, alice), _device_path(client, bob)
        initial = client.get(NOTES, headers=alice).json()
        assert initial == {
            "backend": "llm-note", "entries": [], "count": 0, "categories": [],
            "stats": {"total": 0, "logbook": 0, "archived": 0},
            "pending_migration": False, "pending_count": 0,
        }
        assert not alice_db.exists() and not bob_db.exists()
        assert client.post(NOTES, json=_note()).status_code == 401

        one = client.post(NOTES, headers=alice, json=_note(content="Sonderzeichen %_ und 👩‍💻"))
        assert one.status_code == 201 and one.headers["Cache-Control"] == "no-store"
        assert one.json()["entry"]["content"] == "Sonderzeichen %_ und 👩‍💻"
        two = client.post(NOTES, headers=alice, json=_note(title="Logbucheintrag", entry_type="logbook"))
        assert two.status_code == 201
        second_id = two.json()["entry"]["id"]
        assert alice_db.exists() and not bob_db.exists()
        assert client.get(NOTES, headers=bob).json()["stats"]["total"] == 0
        assert client.post(NOTES, headers=bob, json=_note(title="Andere Notiz")).status_code == 201
        assert bob_db.exists() and alice_db != bob_db
        assert client.post(f"{NOTES}/{second_id}/archive", headers=bob, json={}).status_code == 404
        assert client.get(NOTES, headers=bob).json()["entries"][0]["title"] == "Andere Notiz"

        selected = client.get(NOTES, headers=alice, params={"search": "%_", "limit": 1}).json()
        assert len(selected["entries"]) == 1 and selected["entries"][0]["title"] == "Gedanke"
        assert selected["categories"] == [{"name": "Alltag", "count": 1}]
        assert client.get(NOTES, headers=alice, params={"search": "Andere Notiz"}).json()["entries"] == []
        archive = client.post(f"{NOTES}/{second_id}/archive", headers=alice, json={"reason": "Erledigt"})
        assert archive.json()["entry"]["is_archived"] is True
        assert client.get(NOTES, headers=alice, params={"entry_type": "logbook"}).json()["entries"] == []
        native_entry = public.NoteStore(alice_db).get(second_id)
        assert native_entry.archived_reason == "Erledigt" and native_entry.title == "Logbucheintrag"

    with local_client(create_app(workspace=tmp_path)) as restarted:
        archived = restarted.get(NOTES, headers=alice, params={"include_archived": True, "entry_type": "logbook"}).json()
        assert archived["stats"] == {"total": 2, "logbook": 1, "archived": 1}
        assert archived["entries"][0]["id"] == second_id
        restored = restarted.post(f"{NOTES}/{second_id}/unarchive", headers=alice, json={})
        assert restored.json()["entry"]["is_archived"] is False
        assert restarted.get(NOTES, headers=bob).json()["stats"]["total"] == 1
        assert restarted.post("/api/device-auth/logout", headers=alice).status_code == 204
        assert restarted.get(NOTES, headers=alice).status_code == 401


def test_invalid_or_unavailable_notes_fail_closed_and_never_adopt_foreign_file(tmp_path):
    pytest.importorskip("llm_note")
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        for invalid in (
            _note(content="  "), _note(content="a" * 16_001), _note(entry_type="task"),
            _note(title="bad\0text"), _note(source="foreign"), _note(device_id="fake"),
        ):
            error = client.post(NOTES, headers=auth, json=invalid)
            assert error.status_code == 422 and error.json() == {"detail": "invalid_note_fields"}
        oversized = client.post(
            NOTES, headers={**auth, "Content-Type": "application/json"}, content=b"x" * 200_001,
        )
        assert oversized.status_code == 413
        assert client.get(NOTES, headers=auth, params={"limit": 201}).status_code == 422
        assert client.get(NOTES, headers=auth, params={"entry_type": "task"}).status_code == 422
        assert client.get(NOTES, headers=auth).json()["entries"] == []
        path = _device_path(client, auth)
        assert not path.parent.exists()
        assert client.post(NOTES, headers=auth, json=_note()).status_code == 201
        path.unlink()
        assert client.get(NOTES, headers=auth).json() == {"detail": "notes_store_missing"}
        assert client.post(NOTES, headers=auth, json=_note()).status_code == 503
        assert not path.exists()
        with sqlite3.connect(path) as foreign:
            foreign.execute("CREATE TABLE unrelated (content TEXT)")
        assert client.get(NOTES, headers=auth).status_code == 503
        with sqlite3.connect(path) as inspection:
            assert inspection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("unrelated",)]


@pytest.mark.parametrize("step", ["touch", "schema", "rename"])
def test_a_crash_while_creating_the_store_does_not_lock_the_device_out(tmp_path, monkeypatch, step):
    public = pytest.importorskip("llm_note")
    with local_client(create_app(workspace=tmp_path), raise_server_exceptions=False) as client:
        auth = device_headers(client)
        target = {"touch": (Path, "touch"), "schema": (public.NoteStore, "_init_schema"), "rename": (Path, "rename")}

        def die(*_args, **_kwargs):
            raise KeyError("power loss") if step == "schema" else OSError("power loss")

        with monkeypatch.context() as patch:
            patch.setattr(*target[step], die)
            assert client.post(NOTES, headers=auth, json=_note()).status_code >= 400
        assert client.get(NOTES, headers=auth).json()["entries"] == []
        assert client.post(NOTES, headers=auth, json=_note()).status_code == 201
        assert client.get(NOTES, headers=auth).json()["stats"]["total"] == 1


def test_concurrent_first_writes_share_only_the_same_device_store(tmp_path):
    pytest.importorskip("llm_note")
    app = create_app(workspace=tmp_path)
    with local_client(app) as client:
        auth = device_headers(client)

    def write(title):
        with local_client(app) as other:
            response = other.post(NOTES, headers=auth, json=_note(title=title))
            assert response.status_code == 201
            return response.json()["entry"]["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(write, ("Erster Eintrag", "Zweiter Eintrag"))) == [1, 2]
    with local_client(app) as client:
        assert client.get(NOTES, headers=auth).json()["stats"]["total"] == 2
