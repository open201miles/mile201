import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_app import device_headers, local_client

from mile201.app import create_app
from mile201.personal_counts import personal_counts

URL = "/api/personal/counts"


def _seed(snapshot):
    with closing(sqlite3.connect(snapshot)) as db:
        db.executescript("""
            CREATE TABLE contacts(name TEXT);
            INSERT INTO contacts VALUES ('synthetic'), ('test');
            CREATE TABLE abo_subscriptions(id INTEGER);
            CREATE TABLE steuer_dokumente(id INTEGER);
            INSERT INTO steuer_dokumente VALUES (1);
        """)


def test_personal_counts(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_COUNTS_DEVICE_ID", raising=False)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        auth = device_headers(client)
        owner = client.get("/api/device-auth/me", headers=auth).json()["id"]
        assert client.get(URL, headers=auth).status_code == 404
        assert URL not in client.get("/api/gui/capabilities", headers=auth).text
        assert URL not in client.get("/openapi.json").json()["paths"]
    monkeypatch.setenv("MILE201_COUNTS_DEVICE_ID", owner)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        snapshot = tmp_path / "state" / "persoenliches.db"
        other = device_headers(client)
        for headers, status in (({}, 401), (other, 404), (auth, 503)):
            result = client.get(URL, headers=headers)
            assert result.status_code == status
            assert result.headers["cache-control"] == "no-store"
            if headers:
                assert result.json() == {"detail": "not_available"}
        assert URL not in client.get("/openapi.json").json()["paths"]
        for headers, visible in ((auth, True), (other, False)):
            caps = client.get("/api/gui/capabilities", headers=headers).json()
            assert any(row["path"] == URL for row in caps["endpoints"]) is visible
        assert client.get(URL, headers=auth).status_code == 503
        assert not snapshot.exists()
        _seed(snapshot)
        before = snapshot.read_bytes()
        response = client.get(URL, headers=auth)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"contacts": 2, "subscriptions": 0, "tax_documents": 1}
        assert client.post(URL, headers=auth).status_code == 405
        assert client.get(URL, headers=other).status_code == 404
        assert snapshot.read_bytes() == before
        snapshot.with_suffix(".db-wal").touch()
        unavailable = client.get(URL, headers=auth)
        assert unavailable.status_code == 503 and unavailable.json() == {"detail": "not_available"}
        assert unavailable.headers["cache-control"] == "no-store"
        assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        assert client.get(URL, headers=auth).status_code == 401


def test_counts_need_device_auth_and_a_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("MILE201_COUNTS_DEVICE_ID", "device")
    legacy = create_app(workspace=tmp_path, device_auth=False, auth_token="test")
    with local_client(legacy) as client:
        headers = {"Authorization": "Bearer test"}
        assert client.get(URL, headers=headers).status_code == 404
        assert URL not in client.get("/api/gui/capabilities", headers=headers).text
    app = create_app(db_path=tmp_path / "standalone.db")
    assert not any(getattr(route, "path", None) == URL for route in app.routes)


def test_read_only_snapshot_is_read_afresh(tmp_path):
    snapshot = tmp_path / "persoenliches.db"
    _seed(snapshot)
    for count in (2, 3):
        before = snapshot.read_bytes()
        for _ in range(2):
            assert personal_counts(tmp_path) == {"contacts": count, "subscriptions": 0, "tax_documents": 1}
            assert list(tmp_path.iterdir()) == [snapshot] and snapshot.read_bytes() == before
        if count == 2:
            with closing(sqlite3.connect(snapshot)) as db:
                db.execute("INSERT INTO contacts VALUES ('later')")
                db.commit()


@pytest.mark.parametrize("kind", [
    "exclusive", "journal", "live_wal", "closed_wal", "shm", "corrupt", "truncated", "extra_page", "view", "hard_link",
])
def test_unavailable_snapshot_never_returns_counts_or_creates_files(tmp_path, kind):
    snapshot = tmp_path / "persoenliches.db"
    _seed(snapshot)
    with closing(sqlite3.connect(snapshot)) as db:
        if kind == "exclusive":
            db.execute("BEGIN EXCLUSIVE")  # No journal yet.
        elif kind == "journal":
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO contacts VALUES ('pending')")
        elif kind in ("live_wal", "closed_wal"):
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            if kind == "closed_wal":
                db.close()
            else:
                db.execute("INSERT INTO contacts VALUES ('pending')")
        elif kind == "shm":
            Path(f"{snapshot}-shm").touch()
        elif kind == "view":
            db.execute("ALTER TABLE contacts RENAME TO inaccessible")
            db.execute("CREATE VIEW contacts AS SELECT * FROM inaccessible")
        elif kind == "hard_link":
            (tmp_path / "alias").hardlink_to(snapshot)
        else:
            db.close()
            original = snapshot.read_bytes()
            snapshot.write_bytes({"corrupt": b"invalid", "truncated": original[:-512],
                                  "extra_page": original + bytes(4096)}[kind])
        before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
        for _ in range(2):
            assert personal_counts(tmp_path) is None
            assert {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


def test_snapshot_changed_during_read_is_rejected(tmp_path, monkeypatch):
    snapshot = tmp_path / "persoenliches.db"
    _seed(snapshot)
    connect = sqlite3.connect

    def change_during_count(*args, **kwargs):
        db = connect(*args, **kwargs)

        def trace(sql):
            if "FROM contacts" in sql:
                Path(f"{snapshot}-journal").touch()

        db.set_trace_callback(trace)
        return db

    monkeypatch.setattr(sqlite3, "connect", change_during_count)
    assert personal_counts(tmp_path) is None
    assert Path(f"{snapshot}-journal").is_file()
