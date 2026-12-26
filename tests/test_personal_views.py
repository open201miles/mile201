"""Synthetic migration fixtures only. No user directories or original data."""

import sqlite3
from contextlib import closing

import pytest
from test_app import device_headers, local_client

from mile201.app import create_app
from mile201.personal_views import CONTACTS, ROUTES, SUBSCRIPTIONS


@pytest.fixture
def device(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_PERSONAL_DEVICE_ID", raising=False)
    monkeypatch.delenv("MILE201_COUNTS_DEVICE_ID", raising=False)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        auth = device_headers(client)
        owner = client.get("/api/device-auth/me", headers=auth).json()["id"]
    return owner, auth


@pytest.fixture
def snapshot(tmp_path, device):
    path = tmp_path / "state" / "persoenliches.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE contacts(id INTEGER PRIMARY KEY, name TEXT, organization TEXT, email TEXT,
                                  phone_mobile TEXT, phone TEXT, is_active INTEGER, notes TEXT);
            INSERT INTO contacts VALUES
                (4,'Example B',NULL,NULL,'','+00 000 02',1,'not-for-output'),
                (2,'Example A','Fictional','example@example.invalid','+00 000 01','not-for-output',1,NULL),
                (1,'not-for-output',NULL,NULL,NULL,NULL,0,NULL);
            CREATE TABLE abo_subscriptions(id INTEGER PRIMARY KEY, name TEXT, anbieter TEXT,
                betrag_monatlich REAL, zahlungsintervall TEXT, aktiv INTEGER, bestaetigt INTEGER, kuendigungslink TEXT);
            INSERT INTO abo_subscriptions VALUES
                (1,'Fixture','Example',2.50,'monthly',1,1,'not-for-output'),
                (2,'Candidate',NULL,NULL,NULL,1,0,NULL),
                (3,'Dismissed',NULL,0,NULL,0,1,NULL),
                (4,'Unknown',NULL,1e999,NULL,NULL,NULL,NULL);
            CREATE TABLE steuer_dokumente(note TEXT);
            INSERT INTO steuer_dokumente VALUES ('not-for-output');
        """)
    return path


def test_grant_is_independent_of_counts(tmp_path, device, monkeypatch):
    owner, auth = device
    monkeypatch.setenv("MILE201_COUNTS_DEVICE_ID", owner)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        for path in ROUTES:
            assert client.get(path, headers=auth).status_code == 404
            assert path not in client.get("/api/gui/capabilities", headers=auth).text
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    for app in (create_app(workspace=tmp_path, device_auth=False, auth_token="example"),
                create_app(db_path=tmp_path / "standalone.db"),
                create_app(db_path=tmp_path / "state" / "mile201.db", workspace=tmp_path / "other")):
        assert not any(getattr(route, "path", None) in ROUTES for route in app.routes)


@pytest.mark.parametrize("path", ROUTES)
def test_device_boundary_and_unavailable_snapshot(tmp_path, device, monkeypatch, path):
    owner, auth = device
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        other = device_headers(client)
        assert path not in client.get("/openapi.json").json()["paths"]
        for headers, status in (({}, 401), (other, 404), (auth, 503)):
            result = client.get(path, headers=headers)
            assert result.status_code == status
            assert result.headers["cache-control"] == "no-store"
            if headers:
                assert result.json() == {"detail": "not_available"}
        assert not (tmp_path / "state" / "persoenliches.db").exists()
        for headers, visible in ((auth, True), (other, False)):
            caps = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
            assert any(row["path"] == path and row["method"] == "GET" and row["available"] for row in caps) is visible
            assert not any(row["path"] == "/api/personal/counts" for row in caps)
        assert client.get(path + "?limit=0", headers=other).status_code == 404
        assert client.post(path, headers=auth).status_code == 405
        assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        assert client.get(path, headers=auth).status_code == 401


def test_projection_pagination_and_no_snapshot_changes(tmp_path, device, snapshot, monkeypatch):
    owner, auth = device
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    before = snapshot.read_bytes()
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        first = client.get(CONTACTS + "?limit=1", headers=auth)
        assert first.headers["cache-control"] == "no-store"
        assert first.json() == {"total": 2, "offset": 0, "limit": 1, "next_offset": 1,
                                "items": [{"id": 2, "name": "Example A", "organization": "Fictional",
                                           "email": "example@example.invalid", "phone": "+00 000 01"}]}
        second = client.get(CONTACTS + "?offset=1&limit=1", headers=auth).json()
        assert second["next_offset"] is None and second["items"][0]["phone"] == "+00 000 02"
        result = client.get(SUBSCRIPTIONS, headers=auth)
        assert "not-for-output" not in result.text
        assert result.json()["total"] == 4 and result.json()["limit"] == 50
        items = result.json()["items"]
        assert items[0] == {"id": 1, "name": "Fixture", "provider": "Example", "amount": 2.5,
                            "currency": None, "interval": "monthly", "status": "confirmed"}
        assert [row["status"] for row in items] == ["confirmed", "unconfirmed", "inactive", None]
        assert items[3]["amount"] is None
        assert client.get(SUBSCRIPTIONS + "?offset=4", headers=auth).json()["items"] == []
        for query in ("limit=0", "limit=101", "offset=-1", "offset=0&offset=2", "name=not-for-output"):
            bad = client.get(CONTACTS + "?" + query, headers=auth)
            assert bad.status_code == 400 and bad.json() == {"detail": "invalid_page"}
    assert snapshot.read_bytes() == before


@pytest.mark.parametrize("issue", ["wal", "view", "shape", "race", "duplicate_ids"])
def test_snapshot_guards_apply_to_rows(tmp_path, device, snapshot, monkeypatch, issue):
    owner, auth = device
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        if issue == "wal":
            snapshot.with_suffix(".db-wal").touch()
        elif issue == "race":
            connect = sqlite3.connect

            def changed(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_trace_callback(lambda sql: snapshot.with_suffix(".db-journal").touch()
                                      if "FROM contacts" in sql else None)
                return db

            monkeypatch.setattr(sqlite3, "connect", changed)
        else:
            with closing(sqlite3.connect(snapshot)) as db:
                db.execute("ALTER TABLE contacts RENAME TO old")
                db.execute({"view": "CREATE VIEW contacts AS SELECT * FROM old",
                            "shape": "CREATE TABLE contacts (id INTEGER PRIMARY KEY, name TEXT)",
                            "duplicate_ids": "CREATE TABLE contacts (id INTEGER, name TEXT, is_active INTEGER)"}[issue])
        result = client.get(CONTACTS, headers=auth)
        assert result.status_code == 503 and result.json() == {"detail": "not_available"}


def test_minimal_snapshot_and_optional_fields(tmp_path, device, monkeypatch):
    owner, auth = device
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    path = tmp_path / "state" / "persoenliches.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE contacts(id INTEGER PRIMARY KEY, name TEXT, is_active INTEGER);
            CREATE TABLE abo_subscriptions(id INTEGER PRIMARY KEY, name TEXT, aktiv INTEGER);
            INSERT INTO abo_subscriptions VALUES (1,'Example',1);
        """)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        assert client.get(CONTACTS, headers=auth).json() == {
            "items": [], "offset": 0, "total": 0, "limit": 50, "next_offset": None,
        }
        assert client.get(SUBSCRIPTIONS, headers=auth).json()["items"] == [
            {"id": 1, "name": "Example", "amount": None, "interval": None, "currency": None,
             "provider": None, "status": None},
        ]
